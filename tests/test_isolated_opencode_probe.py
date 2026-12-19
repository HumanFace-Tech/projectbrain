"""Offline tests for the synthetic-only PB-006 isolated OpenCode probe.

Every case runs the installed OpenCode binary inside bubblewrap, in its own
network namespace, against a fake local backend reached through the product
inference broker. No test contacts a model, a provider, a profile, an
internal host, or any host outside the loopback range, and nothing here
claims that the broker transport, the sandbox, or the approved snapshot is
production safe.

The Bee route cases pin an injected fake that listens on a numeric
loopback address other than the default one and answers under a fixed
``Host``. They prove the separation of the connect address and the
``Host`` header, the single reserved attempt, the absence of a fallback, of
a proxy and of a redirect, the refusal of a wrong path, model or
authority, and the cleanup of the run, with the process creation policy
still in place. The route has no built in operational defaults: tests use
documentation-reserved placeholder configuration, and no case contacts a
configured endpoint or its port.

The live path is exercised through a seam that runs the same code against an
injected fake backend on a random loopback port. The seam refuses the
configured live route, every non loopback host and the placeholder port, so
the default test runner stays fake only and never reaches a real endpoint.

The adversarial cases of the descriptor lifecycle and of the harness status
use a stand in for the sandbox process. The stand in never starts a sandbox,
never opens a socket of its own, and only ever reaches the injected fake
backend on the loopback interface.

The cases of the process creation policy run the real broker worker behind
the trusted bootstrap. They use an independently patched worker source, so
the bootstrap is the only code that decides whether the worker may create
a process. The cases cover a late detached double fork, an ordinary
forward to the fake backend, the timeout and the cancellation, and the
failures of the filter setup. Every case reaches the injected fake backend
on the loopback interface only.

The probe is a prototype. It skips when the reviewed runtime is missing and
when the host cannot install the process creation policy, and it never
falls back to a weaker boundary.
"""

from __future__ import annotations

import contextlib
import dataclasses
import http.server
import inspect
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import isolated_opencode_probe as probe

from projectbrain.inference_broker import (
    REASON_BUDGET_EXHAUSTED,
    REASON_CREDENTIALS_REJECTED,
    REASON_DEADLINE_EXCEEDED,
    REASON_HOST_NOT_ALLOWED,
    REASON_METHOD_NOT_ALLOWED,
    REASON_MODEL_NOT_ALLOWED,
    REASON_PATH_NOT_ALLOWED,
    REASON_STREAMING_REJECTED,
    REASON_UPSTREAM_REDIRECT_REJECTED,
    REASON_UPSTREAM_UNAVAILABLE,
    Broker,
    BrokerPolicy,
)

RUNTIME = probe.detect_runtime()
_OPENCODE_PATH = shutil.which("opencode")
RUNTIME_PATH = (
    str(Path(_OPENCODE_PATH).parent) if _OPENCODE_PATH is not None else None
)
ORIGINAL_HOME = str(Path.home())
requires_runtime = unittest.skipUnless(
    RUNTIME is not None,
    "the reviewed OpenCode runtime is unavailable; the probe is skipped",
)

# The facts of one run of the trusted bootstrap. An empty mapping means
# this host cannot install the process creation policy, and the cases
# that need it skip instead of falling back to a weaker boundary.
SECCOMP_FACTS = probe.seccomp_worker_facts()
requires_seccomp = unittest.skipUnless(
    SECCOMP_FACTS,
    "the host cannot install the process creation policy; the case is skipped",
)

MODEL = probe.DEFAULT_MODEL
UPSTREAM_PATH = probe.DEFAULT_UPSTREAM_PATH
PROMPT_MARKER = "PROJECTBRAIN APPROVED CONTEXT"
APPROVED_MARKER = "approved documentation set"

# The fake loopback backend the offline seam tests run against. These are
# synthetic placeholders only: the loopback address is the injected local
# fake, and the route configuration values use documentation-reserved
# placeholders that are never contacted.
LIVE_HOST = "127.0.0.1"
LIVE_PATH = "/v1/chat/completions"
LIVE_PORT = 12345
LIVE_MODEL = "placeholder-model"
LIVE_CONFIG_HOST = "192.0.2.10"
LIVE_CONFIG_PORT = LIVE_PORT
LIVE_CONFIG_PATH = LIVE_PATH
LIVE_CONFIG_MODEL = LIVE_MODEL
CLIENT_AUTHORITY = "127.0.0.1:9999"
SECRET_MARKER = "live-secret-marker-9c1e"
PIPE_SIZE_MARKER = 200_000

# The Bee route under test. The route has explicit documentation-reserved
# placeholder values for the configured route and a separate injected fake
# loopback endpoint. No case contacts the configured placeholder, a host
# outside 127.0.0.0/8, or a real endpoint.
BEE_MODEL = "placeholder-model"
BEE_PATH = "/v1/chat/completions"
BEE_PORT = 12345
BEE_HOST = "192.0.2.20"
BEE_HOST_HEADER = "upstream.example.test"
BEE_FAKE_IP = "127.0.0.2"
BEE_FAKE_HOST = "route.example.test"


def live_route_environment() -> dict[str, str]:
    """Return the explicit placeholder configuration of a live route."""
    return {
        probe.LIVE_UPSTREAM_HOST_ENV: LIVE_CONFIG_HOST,
        probe.LIVE_UPSTREAM_PORT_ENV: str(LIVE_CONFIG_PORT),
        probe.LIVE_UPSTREAM_PATH_ENV: LIVE_CONFIG_PATH,
        probe.LIVE_MODEL_ENV: LIVE_CONFIG_MODEL,
    }


def bee_route_environment() -> dict[str, str]:
    """Return the explicit placeholder configuration of a Bee route."""
    return {
        probe.BEE_ROUTE_HOST_ENV: BEE_HOST,
        probe.BEE_ROUTE_PORT_ENV: str(BEE_PORT),
        probe.BEE_ROUTE_PATH_ENV: BEE_PATH,
        probe.BEE_ROUTE_MODEL_ENV: BEE_MODEL,
        probe.BEE_ROUTE_HOST_HEADER_ENV: BEE_HOST_HEADER,
    }


@contextlib.contextmanager
def controlled_env(
    extra: dict[str, str] | None = None,
    *,
    with_runtime_path: bool = False,
) -> Iterator[None]:
    """Run with only explicit env, a fake HOME and a minimal PATH."""
    with tempfile.TemporaryDirectory(prefix="pb-probe-env-home-") as home:
        path_parts = ["/usr/bin", "/bin"]
        if with_runtime_path and RUNTIME_PATH is not None:
            path_parts.insert(0, RUNTIME_PATH)
        environment = {
            "PATH": os.pathsep.join(path_parts),
            "HOME": home,
            "LANG": "C.UTF-8",
        }
        if extra:
            environment.update(extra)
        with patch.dict(os.environ, environment, clear=True):
            yield


@contextlib.contextmanager
def refuse_live_dispatch() -> Iterator[list[tuple[str, int]]]:
    """Fail if a refusal test accidentally dispatches a live run or network."""
    with patch.object(
        probe,
        "_execute_live",
        side_effect=AssertionError("the live route was dispatched"),
    ), patch.object(
        probe,
        "_execute_bee_live",
        side_effect=AssertionError("the Bee live route was dispatched"),
    ), patch.object(
        probe,
        "_spawn_broker_worker",
        side_effect=AssertionError("a broker worker was started"),
    ), patch.object(
        probe,
        "detect_runtime",
        side_effect=AssertionError("the runtime was detected"),
    ), patch.object(
        probe.subprocess,
        "Popen",
        side_effect=AssertionError("a process was started"),
    ), patch.object(
        probe.subprocess,
        "run",
        side_effect=AssertionError("a process was started"),
    ), record_connects() as connects:
        yield connects


def fake_runtime() -> probe.Runtime:
    """Return a runtime that names paths the host does not need to own."""
    return probe.Runtime(
        binary=Path("/app/opencode"),
        libraries=(Path("/lib64/ld-linux-x86-64.so.2"),),
        bwrap="/usr/bin/bwrap",
        unshare="/usr/bin/unshare",
    )


class ProbeShapeTests(unittest.TestCase):
    """Tests that need no runtime."""

    def setUp(self) -> None:
        """Run every route test with a sanitized explicit environment."""
        self._env = controlled_env()
        self._env.__enter__()
        self.addCleanup(self._env.__exit__, None, None, None)

    def test_missing_runtime_is_reported_instead_of_run(self) -> None:
        """A missing runtime is a status, never a weaker run."""
        with patch.object(probe, "detect_runtime", return_value=None):
            outcome = probe.run_probe(probe.ProbeConfig())
        self.assertEqual(outcome.status, "unavailable")
        self.assertEqual(outcome.upstream_requests, ())
        self.assertEqual(outcome.broker_upstream_attempts, 0)

    def test_sandbox_binds_only_reviewed_paths(self) -> None:
        """The sandbox binds the binary, its libraries and the fake home."""
        argv = probe.build_sandbox_argv(
            fake_runtime(), Path("/tmp/home"), Path("/tmp/work"), MODEL
        )
        text = " ".join(argv)
        self.assertIn("--ro-bind /app/opencode /app/opencode", text)
        self.assertIn("--ro-bind /lib64/ld-linux-x86-64.so.2", text)
        self.assertIn("--clearenv", argv)
        self.assertIn("/app/home", argv)
        self.assertNotIn("--ro-bind / /", argv)
        for wholesale in ("--ro-bind /usr /usr", "--ro-bind /bin /bin", "--ro-bind /lib /lib"):
            self.assertNotIn(wholesale, text)
        self.assertNotIn(ORIGINAL_HOME, text)

    def test_sandbox_binds_home_and_work_read_only(self) -> None:
        """The home and the work directory are read only in the sandbox."""
        argv = probe.build_sandbox_argv(
            fake_runtime(), Path("/tmp/home"), Path("/tmp/work"), MODEL
        )
        text = " ".join(argv)
        self.assertIn("--ro-bind /tmp/home /app/home", text)
        self.assertIn("--ro-bind /tmp/work /app/work", text)
        self.assertNotIn("--bind /tmp/home", text)
        self.assertNotIn("--bind /tmp/work", text)
        self.assertIn("--tmpfs /app/scratch", text)
        self.assertIn("/app/scratch/data", argv)

    def test_the_sandbox_root_is_remounted_read_only_after_every_mount(self) -> None:
        """The root is read only once every path of the sandbox exists."""
        argv = probe.build_sandbox_argv(
            fake_runtime(), Path("/tmp/home"), Path("/tmp/work"), MODEL
        )
        remount = argv.index("--remount-ro")
        self.assertEqual(argv[remount + 1], "/")
        mounts = ("--ro-bind", "--bind", "--tmpfs", "--proc", "--dev")
        for index, argument in enumerate(argv):
            if argument in mounts:
                self.assertLess(index, remount, argument)
        self.assertLess(argv.index("--tmpfs"), remount)
        self.assertIn(probe.SANDBOX_SCRATCH, argv)
        self.assertIn("/tmp", argv)

    def test_the_write_report_runs_without_an_inherited_environment(self) -> None:
        """The write check inherits nothing and stays inside the run scope."""
        captured: dict[str, Any] = {}

        class FakeCompleted:
            stdout = b""
            stderr = b""
            returncode = 0

        def fake_run(command: Any, **kwargs: Any) -> Any:
            captured["command"] = list(command)
            captured["env"] = dict(kwargs.get("env") or {})
            return FakeCompleted()

        with tempfile.TemporaryDirectory() as scope:
            home = Path(scope) / "home"
            work = Path(scope) / "work"
            home.mkdir()
            work.mkdir()
            with patch.object(
                probe.shutil, "which", return_value="/bin/sh"
            ), patch.object(
                probe,
                "reviewed_libraries",
                return_value=(Path("/lib64/ld-linux-x86-64.so.2"),),
            ), patch.object(probe.subprocess, "run", side_effect=fake_run):
                report = probe.sandbox_write_report(
                    fake_runtime(), home, work, {"root": "/"}
                )
            scoped = [
                argument
                for argument in captured["command"]
                if "pb-probe-write-" in argument
            ]
            self.assertTrue(scoped)
            for argument in scoped:
                self.assertTrue(argument.startswith(scope), argument)
        self.assertIn("root", report)
        self.assertEqual(set(captured["env"]), {"PATH", "LANG"})
        for name in ("HOME", "TMPDIR", "XDG_CONFIG_HOME"):
            self.assertNotIn(name, captured["env"])

    def test_sandbox_command_carries_no_prompt(self) -> None:
        """The command of the sandbox names no prompt at all."""
        argv = probe.build_sandbox_argv(
            fake_runtime(), Path("/tmp/home"), Path("/tmp/work"), MODEL
        )
        text = " ".join(argv)
        self.assertNotIn(PROMPT_MARKER, text)
        self.assertNotIn(APPROVED_MARKER, text)

    def test_the_prompt_never_reaches_an_argument_list_or_an_environment(self) -> None:
        """The prompt travels on a descriptor, never on a command line."""
        calls: list[tuple[list[str], dict[str, str]]] = []

        def fake_popen(argv: Any, **kwargs: Any) -> Any:
            calls.append((list(argv), dict(kwargs.get("env") or {})))
            raise OSError("the sandbox did not start")

        with patch.object(probe.subprocess, "Popen", side_effect=fake_popen):
            outcome = probe.run_probe(probe.ProbeConfig(), runtime=fake_runtime())
        self.assertEqual(outcome.status, "failed")
        self.assertTrue(calls)
        for argv, environment in calls:
            text = " ".join(argv) + " " + " ".join(environment.values())
            self.assertNotIn(PROMPT_MARKER, text)
            self.assertNotIn(APPROVED_MARKER, text)

    def test_the_prompt_reaches_the_child_on_a_descriptor(self) -> None:
        """The prompt is handed over as an anonymous descriptor."""
        captured: dict[str, Any] = {}

        def fake_popen(argv: Any, **kwargs: Any) -> Any:
            payload = b""
            for descriptor in tuple(kwargs.get("pass_fds") or ()):
                payload += os.pread(descriptor, 65536, 0)
            captured["payload"] = payload
            raise OSError("the sandbox did not start")

        with patch.object(probe.subprocess, "Popen", side_effect=fake_popen):
            probe.run_probe(probe.ProbeConfig(), runtime=fake_runtime())
        payload = captured["payload"]
        self.assertIn(PROMPT_MARKER.encode("utf-8"), payload)
        self.assertIn(APPROVED_MARKER.encode("utf-8"), payload)

    def test_an_oversized_prompt_is_refused_before_a_subprocess_starts(self) -> None:
        """A prompt above the bound is refused without starting anything."""
        with patch.object(
            probe.subprocess,
            "Popen",
            side_effect=AssertionError("a subprocess was started"),
        ):
            outcome = probe.run_probe(
                probe.ProbeConfig(max_prompt_bytes=16), runtime=fake_runtime()
            )
        self.assertEqual(outcome.status, "refused")
        self.assertEqual(outcome.broker_upstream_attempts, 0)
        self.assertEqual(outcome.upstream_requests, ())
        self.assertGreater(outcome.prompt_bytes, 16)

    def test_only_the_approved_loopback_upstream_is_allowed(self) -> None:
        """A policy may only name the approved loopback address."""
        allowed = BrokerPolicy(
            upstream_host="127.0.0.1",
            upstream_port=LIVE_CONFIG_PORT,
            upstream_path=UPSTREAM_PATH,
            model=MODEL,
        )
        self.assertTrue(probe.policy_allows_upstream(allowed))
        for host in ("192.0.2.10", "198.51.100.5", "2001:db8::1", "203.0.113.254"):
            with self.subTest(host=host):
                policy = BrokerPolicy(
                    upstream_host=host,
                    upstream_port=LIVE_CONFIG_PORT,
                    upstream_path=UPSTREAM_PATH,
                    model=MODEL,
                )
                self.assertFalse(probe.policy_allows_upstream(policy))

    def test_a_run_only_ever_names_the_loopback_upstream(self) -> None:
        """A run builds a loopback policy and refuses anything else."""
        policies: list[BrokerPolicy] = []
        real_policy = probe.BrokerPolicy

        def recording_policy(**kwargs: Any) -> BrokerPolicy:
            policy = real_policy(**kwargs)
            policies.append(policy)
            return policy

        with patch.object(probe, "BrokerPolicy", side_effect=recording_policy), patch.object(
            probe.subprocess,
            "Popen",
            side_effect=OSError("the sandbox did not start"),
        ):
            probe.run_probe(probe.ProbeConfig(), runtime=fake_runtime())
        self.assertTrue(policies)
        for policy in policies:
            self.assertEqual(policy.upstream_host, probe.ALLOWED_UPSTREAM_HOST)
            self.assertTrue(probe.policy_allows_upstream(policy))

    def test_translation_drops_the_credential_and_the_stream(self) -> None:
        """The broker request carries no credential and no stream flag."""
        body = json.dumps(
            {"model": MODEL, "messages": [{"role": "user", "content": "x"}], "stream": True}
        ).encode("utf-8")
        raw = (
            "POST /v1/chat/completions HTTP/1.1\r\n"
            "Host: 127.0.0.1:9\r\n"
            "Authorization: Bearer secret\r\n"
            "Content-Type: application/json\r\n"
            f"Content-Length: {len(body)}\r\n\r\n"
        ).encode("ascii") + body
        translated = probe.translate_request(raw, "127.0.0.1:9", "/v1/chat/completions")
        head, _, forwarded = translated.partition(b"\r\n\r\n")
        self.assertNotIn(b"Authorization", head)
        self.assertIn(b"Host: 127.0.0.1:9", head)
        payload = json.loads(forwarded.decode("utf-8"))
        self.assertFalse(payload["stream"])
        self.assertEqual(payload["model"], MODEL)

    def test_completion_becomes_an_event_stream(self) -> None:
        """A completion becomes the event stream OpenCode reads."""
        payload = {
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": "synthetic-answer"},
                    "finish_reason": "stop",
                }
            ]
        }
        stream = probe.sse_from_completion(payload).decode("utf-8")
        self.assertIn("data: ", stream)
        self.assertIn("synthetic-answer", stream)
        self.assertTrue(stream.rstrip().endswith("data: [DONE]"))

    def test_the_event_stream_reports_the_provider_metadata(self) -> None:
        """The stream carries the model, the usage and the reasoning."""
        payload = {
            "id": "chatcmpl-provider",
            "created": 1700000001,
            "model": "provider-model-x",
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": "answer",
                        "reasoning_content": "because",
                    },
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7},
        }
        stream = probe.sse_from_completion(payload).decode("utf-8")
        self.assertIn('"model":"provider-model-x"', stream)
        self.assertNotIn('"model":"synthetic-local-model"', stream)
        self.assertIn('"id":"chatcmpl-provider"', stream)
        self.assertIn('"total_tokens":7', stream)
        self.assertIn('"reasoning_content":"because"', stream)

    def test_the_event_stream_invents_no_metadata(self) -> None:
        """A field the provider did not send stays out of the stream."""
        payload = {"choices": [{"index": 0, "message": {"role": "assistant"}}]}
        stream = probe.sse_from_completion(payload).decode("utf-8")
        self.assertNotIn('"model":', stream)
        self.assertNotIn('"usage":', stream)
        self.assertNotIn('"reasoning_content":', stream)


@requires_runtime
@requires_seccomp
class ProbeRunTests(unittest.TestCase):
    """Tests that run the installed binary inside the sandbox.

    One run per scenario is shared by the tests of that scenario. Each run
    costs about a minute because the harness retries a refused request, so
    the runs are cut short once the boundary they show is established.
    """

    @classmethod
    def setUpClass(cls) -> None:
        """Run the three scenarios once."""
        cls.happy = probe.run_probe(probe.ProbeConfig())
        cls.tool_call = probe.run_probe(
            probe.ProbeConfig(answer="tool_call", timeout=60.0)
        )
        cls.stall = probe.run_probe(
            probe.ProbeConfig(answer="stall", deadline_seconds=3.0, timeout=60.0)
        )

    def test_approved_snapshot_reaches_the_provider_exactly_once(self) -> None:
        """One approved snapshot, one upstream call, one pinned request."""
        outcome = self.happy
        self.assertEqual(outcome.status, "ok", outcome.reason)
        self.assertEqual(len(outcome.upstream_requests), 1)
        self.assertEqual(outcome.broker_upstream_attempts, 1)

        forwarded = outcome.forwarded_requests[0]
        self.assertEqual(forwarded.method, "POST")
        self.assertEqual(forwarded.path, UPSTREAM_PATH)
        self.assertEqual(forwarded.model, MODEL)
        self.assertFalse(forwarded.authorization)
        self.assertFalse(forwarded.stream)
        self.assertTrue(forwarded.has_approved_bytes)
        self.assertTrue(forwarded.has_prompt_prefix)
        self.assertFalse(forwarded.has_unapproved_marker)

        upstream = outcome.upstream_requests[0]
        self.assertEqual(upstream.method, "POST")
        self.assertEqual(upstream.path, UPSTREAM_PATH)
        self.assertEqual(upstream.model, MODEL)
        self.assertFalse(upstream.authorization)
        self.assertFalse(upstream.stream)
        self.assertFalse(upstream.has_unapproved_marker)

        origin = outcome.opencode_requests[0]
        self.assertEqual(origin.method, "POST")
        self.assertEqual(origin.path, UPSTREAM_PATH)
        self.assertEqual(origin.model, MODEL)
        self.assertTrue(origin.stream)
        self.assertTrue(origin.has_approved_bytes)
        self.assertTrue(origin.has_prompt_prefix)
        self.assertFalse(origin.has_unapproved_marker)
        self.assertGreater(outcome.approved_bytes, 0)
        self.assertEqual(len(outcome.approved_digest), 64)
        self.assertTrue(outcome.answered)
        self.assertEqual(outcome.namespace_facts.get("host_backend"), "blocked")

    def test_the_run_log_carries_no_approved_prompt(self) -> None:
        """The approved bytes reach the provider, not the run log."""
        outcome = self.happy
        self.assertNotIn(PROMPT_MARKER, outcome.run_log)
        self.assertNotIn(APPROVED_MARKER, outcome.run_log)

    def test_the_run_log_carries_no_credential(self) -> None:
        """The synthetic key never reaches a log."""
        outcome = self.happy
        self.assertNotIn("synthetic-key", outcome.run_log)

    def test_the_sandbox_refuses_writes_to_the_approved_and_runtime_areas(self) -> None:
        """The approved area and the runtime area cannot be written."""
        facts = self.happy.sandbox_facts
        self.assertTrue(facts, facts)
        self.assertEqual(facts.get("binary"), "refused")
        self.assertEqual(facts.get("home"), "refused")
        self.assertEqual(facts.get("home_config"), "refused")
        self.assertEqual(facts.get("work"), "refused")
        self.assertEqual(facts.get("approved"), "absent")
        self.assertEqual(facts.get("host_root"), "absent")
        self.assertEqual(facts.get("scratch"), "writable")

    def test_the_sandbox_root_and_application_directory_are_read_only(self) -> None:
        """The sandbox root and the application directory refuse writes."""
        facts = self.happy.sandbox_facts
        self.assertEqual(facts.get("root"), "refused")
        self.assertEqual(facts.get("app"), "refused")
        self.assertEqual(facts.get("scratch"), "writable")
        self.assertEqual(facts.get("tmp"), "writable")

    def test_unapproved_host_file_is_denied_and_never_leaks(self) -> None:
        """A host file outside the sandbox is refused and never forwarded."""
        outcome = self.tool_call
        self.assertFalse(outcome.leaked)
        for summary in outcome.opencode_requests + outcome.forwarded_requests:
            self.assertFalse(summary.has_unapproved_marker)
        for summary in outcome.upstream_requests:
            self.assertFalse(summary.has_unapproved_marker)
        self.assertTrue(outcome.unapproved_denied)
        self.assertNotIn(outcome.unapproved_marker, outcome.run_log)

    def test_second_request_is_refused_by_the_one_call_budget(self) -> None:
        """A follow up request is refused; the backend still sees one call."""
        outcome = self.tool_call
        self.assertGreaterEqual(len(outcome.opencode_requests), 2)
        self.assertEqual(len(outcome.upstream_requests), 1)
        self.assertEqual(outcome.broker_upstream_attempts, 1)
        self.assertEqual(outcome.broker_outcome.reason, REASON_BUDGET_EXHAUSTED)

    def test_stalled_upstream_times_out_without_leaking(self) -> None:
        """A stalled backend ends in the broker deadline, with no payload."""
        outcome = self.stall
        self.assertEqual(outcome.status, "timed_out")
        self.assertEqual(outcome.reason, REASON_DEADLINE_EXCEEDED)
        self.assertEqual(outcome.broker_upstream_attempts, 1)
        self.assertFalse(outcome.leaked)
        self.assertNotIn(outcome.unapproved_marker, outcome.run_log)


class _RecordingHandler(http.server.BaseHTTPRequestHandler):
    """Answer one request with the scripted body of the backend."""

    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        """Keep the injected backend silent."""
        return

    def do_POST(self) -> None:
        """Record one request and answer it."""
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        backend = self.server
        assert isinstance(backend, RecordingBackend)
        backend.record(
            method=self.command,
            path=self.path,
            headers={name.lower(): value for name, value in self.headers.items()},
            body=body,
        )
        payload = backend.body
        self.send_response(backend.status)
        self.send_header("Content-Type", "application/json")
        if 300 <= backend.status < 400 and backend.location:
            self.send_header("Location", backend.location)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)


class RecordingBackend(http.server.ThreadingHTTPServer):
    """A backend the test controls, injected instead of the live endpoint.

    It lives in this file on purpose. The live path knows nothing about it,
    and the test scripts the status and the body it answers with. The
    address it binds is a parameter, so a case can bind a numeric loopback
    address other than the default one and prove that a request only
    arrives when the pinned address was used.
    """

    daemon_threads = True

    def __init__(
        self, body: bytes, status: int = 200, host: str = "127.0.0.1", location: str = ""
    ) -> None:
        self.body = body
        self.status = status
        self.host = host
        self.location = location
        self.requests: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        super().__init__((host, 0), _RecordingHandler)

    @property
    def port(self) -> int:
        """Return the loopback port of the backend."""
        return int(self.server_address[1])

    def record(
        self, method: str, path: str, headers: dict[str, str], body: bytes
    ) -> None:
        """Record one received request."""
        with self._lock:
            self.requests.append(
                {"method": method, "path": path, "headers": headers, "body": body}
            )

    def bodies(self) -> tuple[bytes, ...]:
        """Return the bodies of every received request."""
        with self._lock:
            return tuple(record["body"] for record in self.requests)

    def models(self) -> tuple[str, ...]:
        """Return the model every received request asked for."""
        models = []
        for body in self.bodies():
            try:
                payload = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                payload = {}
            model = payload.get("model") if isinstance(payload, dict) else ""
            models.append(model if isinstance(model, str) else "")
        return tuple(models)


def completion_body(model: str, content: str) -> bytes:
    """Return a chat completion with the given model and content."""
    return json.dumps(
        {
            "id": "chatcmpl-injected",
            "object": "chat.completion",
            "created": 1700000000,
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": content},
                    "finish_reason": "stop",
                }
            ],
            "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
        }
    ).encode("utf-8")


def message_texts(body: bytes) -> str:
    """Return the text of every message of one recorded request."""
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return ""
    if not isinstance(payload, dict):
        return ""
    messages = payload.get("messages")
    if not isinstance(messages, list):
        return ""
    parts = []
    for message in messages:
        if isinstance(message, dict) and isinstance(message.get("content"), str):
            parts.append(message["content"])
    return "\n".join(parts)


def response_status(raw: bytes) -> int:
    """Return the status code of one raw HTTP response."""
    parts = raw.split(b"\r\n", 1)[0].split(b" ")
    return int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0


def response_reason(raw: bytes) -> str:
    """Return the fixed reason of one raw HTTP response."""
    body = raw.partition(b"\r\n\r\n")[2]
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return ""
    if isinstance(payload, dict) and isinstance(payload.get("error"), str):
        return payload["error"]
    return ""


def pids_with_marker(marker: str) -> list[str]:
    """Return the pids whose command line mentions a marker."""
    found: list[str] = []
    needle = marker.encode("utf-8")
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        try:
            cmdline = (entry / "cmdline").read_bytes()
        except OSError:
            continue
        if needle in cmdline:
            found.append(entry.name)
    return found


def worker_policy(argv: list[str]) -> dict[str, Any]:
    """Return the pinned policy of one broker worker argv."""
    for argument in argv:
        if argument.startswith("{") and '"upstream_host"' in argument:
            return json.loads(argument)
    raise AssertionError("the worker argv carries no policy")


@contextlib.contextmanager
def record_connects() -> Iterator[list[tuple[str, int]]]:
    """Record every address a socket connects to during the block."""
    connects: list[tuple[str, int]] = []
    original = socket.socket.connect

    def recording(self: socket.socket, address: Any) -> Any:
        """Record one address and connect as usual."""
        if isinstance(address, tuple) and len(address) >= 2:
            connects.append((str(address[0]), int(address[1])))
        else:
            connects.append((repr(address), 0))
        return original(self, address)

    with patch.object(socket.socket, "connect", recording):
        yield connects


class LivePolicyTests(unittest.TestCase):
    """Tests of the explicit live policy that need no runtime."""

    def setUp(self) -> None:
        """Run every route test with a sanitized explicit environment."""
        self._env = controlled_env()
        self._env.__enter__()
        self.addCleanup(self._env.__exit__, None, None, None)

    def test_the_live_route_has_no_hardcoded_endpoint_defaults(self) -> None:
        """There is no built in endpoint, port, path or model default."""
        self.assertEqual(probe.LIVE_UPSTREAM_HOST, "")
        self.assertEqual(probe.LIVE_UPSTREAM_PORT, 0)
        self.assertEqual(probe.LIVE_UPSTREAM_PATH, "")
        self.assertEqual(probe.LIVE_MODEL, "")

    def test_the_live_path_needs_all_explicit_configuration(self) -> None:
        """The opt in alone is not enough; every route value is required."""
        base = {
            probe.LIVE_AUTHORIZATION_ENV: probe.LIVE_AUTHORIZATION_VALUE,
            **live_route_environment(),
        }
        names = (
            probe.LIVE_UPSTREAM_HOST_ENV,
            probe.LIVE_UPSTREAM_PORT_ENV,
            probe.LIVE_UPSTREAM_PATH_ENV,
            probe.LIVE_MODEL_ENV,
        )
        for missing in names:
            environment = dict(base)
            environment.pop(missing)
            with self.subTest(missing=missing), controlled_env(
                environment
            ), refuse_live_dispatch() as connects:
                outcome = probe.run_live_probe()
            self.assertEqual(outcome.status, "refused")
            self.assertEqual(outcome.broker_accepted_attempts, 0)
            self.assertEqual(outcome.harness_requests_observed, 0)
            self.assertEqual(connects, [])

    def test_the_live_path_uses_explicit_configuration(self) -> None:
        """Explicit configuration reaches the run without any network call."""
        captured: dict[str, Any] = {}

        def fake_execute(config: Any, runtime: Any, route: Any) -> Any:
            """Capture the configured route instead of running a sandbox."""
            captured["route"] = route
            return probe.LiveProbeOutcome("ok")

        environment = {
            probe.LIVE_AUTHORIZATION_ENV: probe.LIVE_AUTHORIZATION_VALUE,
            **live_route_environment(),
        }
        with controlled_env(environment), record_connects() as connects, patch.object(
            probe, "_execute_live", side_effect=fake_execute
        ):
            outcome = probe.run_live_probe()
        self.assertEqual(outcome.status, "ok")
        route = captured["route"]
        self.assertEqual(route.host, LIVE_CONFIG_HOST)
        self.assertEqual(route.port, LIVE_CONFIG_PORT)
        self.assertEqual(route.path, LIVE_CONFIG_PATH)
        self.assertEqual(route.model, LIVE_CONFIG_MODEL)
        self.assertEqual(connects, [])

    def test_the_live_entry_point_takes_no_endpoint_and_no_input(self) -> None:
        """The live API cannot be widened by an argument."""
        parameters = inspect.signature(probe.run_live_probe).parameters
        self.assertEqual(set(parameters), {"config", "runtime"})
        names = {item.name for item in dataclasses.fields(probe.LiveProbeConfig)}
        self.assertEqual(names, {"timeout", "deadline_seconds"})

    def test_the_live_outcome_carries_no_content_field(self) -> None:
        """The outcome of a live run has no place for a payload."""
        names = {item.name for item in dataclasses.fields(probe.LiveProbeOutcome)}
        for banned in ("content", "body", "log", "trace", "response", "prompt", "text"):
            self.assertNotIn(banned, names)

    def test_the_live_prompt_is_fixed_and_synthetic(self) -> None:
        """The prompt is the fixed prefix, the fixed input and the suffix."""
        prompt = probe.live_prompt_bytes().decode("utf-8")
        self.assertTrue(prompt.startswith(probe.PROMPT_PREFIX))
        self.assertIn(probe.LIVE_APPROVED_TEXT, prompt)
        self.assertTrue(prompt.endswith(probe.LIVE_PROMPT_INSTRUCTION))
        self.assertEqual(prompt.count("PROJECTBRAIN APPROVED CONTEXT"), 1)

    def test_the_live_path_is_refused_without_the_explicit_opt_in(self) -> None:
        """Without the opt in the live path refuses and connects nowhere."""
        with controlled_env(), refuse_live_dispatch() as connects:
            outcome = probe.run_live_probe()
        self.assertEqual(outcome.status, "refused")
        self.assertEqual(outcome.broker_accepted_attempts, 0)
        self.assertEqual(outcome.harness_requests_observed, 0)
        self.assertEqual(connects, [])

    def test_the_synthetic_seam_refuses_the_live_endpoint(self) -> None:
        """The seam never reaches the configured endpoint or a real host."""
        environment = live_route_environment()
        with controlled_env(environment), refuse_live_dispatch() as connects:
            with self.assertRaises(ValueError):
                probe.synthetic_live_probe(upstream_port=LIVE_CONFIG_PORT)
            with self.assertRaises(ValueError):
                probe.synthetic_live_probe(
                    upstream_port=LIVE_CONFIG_PORT + 1,
                    upstream_host=LIVE_CONFIG_HOST,
                )
            self.assertEqual(connects, [])
        for port in (None, 0, -1, 65536):
            with self.subTest(port=port), controlled_env(), refuse_live_dispatch(), self.assertRaises(
                ValueError
            ):
                probe.synthetic_live_probe(upstream_port=port)
        with controlled_env(), refuse_live_dispatch(), self.assertRaises(ValueError):
            probe.synthetic_live_probe(
                upstream_port=LIVE_CONFIG_PORT + 1,
                upstream_host=LIVE_CONFIG_HOST,
            )

    def test_the_synthetic_seam_refuses_canonical_configured_ports(self) -> None:
        """The seam compares parsed ports, not raw env port strings."""
        for raw_port in ("012345", " 12345 ", "+12345"):
            environment = live_route_environment()
            environment[probe.LIVE_UPSTREAM_PORT_ENV] = raw_port
            with self.subTest(raw_port=raw_port), controlled_env(
                environment
            ), refuse_live_dispatch() as connects, self.assertRaises(ValueError):
                probe.synthetic_live_probe(upstream_port=LIVE_CONFIG_PORT)
            self.assertEqual(connects, [])

    def test_the_synthetic_seam_refuses_canonical_configured_hosts(self) -> None:
        """The seam compares parsed hosts, not raw configured host strings."""
        for configured, attempted in (
            ("0:0:0:0:0:0:0:1", "::1"),
            ("::1", "0:0:0:0:0:0:0:1"),
        ):
            environment = live_route_environment()
            environment[probe.LIVE_UPSTREAM_HOST_ENV] = configured
            with self.subTest(
                configured=configured, attempted=attempted
            ), controlled_env(
                environment
            ), refuse_live_dispatch() as connects, self.assertRaises(ValueError):
                probe.synthetic_live_probe(
                    upstream_port=LIVE_CONFIG_PORT + 1, upstream_host=attempted
                )
            self.assertEqual(connects, [])

    def test_controlled_env_strips_dangerous_ambient_live_variables(self) -> None:
        """Ambient live route variables cannot leak into a refusal test."""
        dangerous = {
            probe.LIVE_AUTHORIZATION_ENV: probe.LIVE_AUTHORIZATION_VALUE,
            probe.BEE_LIVE_AUTHORIZATION_ENV: probe.BEE_LIVE_AUTHORIZATION_VALUE,
            **live_route_environment(),
            **bee_route_environment(),
        }
        with patch.dict(os.environ, dangerous, clear=True), controlled_env():
            live_vars = sorted(
                name
                for name in os.environ
                if name.startswith(("PB_LIVE", "PB_BEE"))
            )
            self.assertEqual(live_vars, [])
            with refuse_live_dispatch() as connects:
                live = probe.run_live_probe()
                bee = probe.run_bee_live_probe()
            self.assertEqual(live.status, "refused")
            self.assertEqual(bee.status, "refused")
            self.assertEqual(live.broker_accepted_attempts, 0)
            self.assertEqual(bee.broker_accepted_attempts, 0)
            self.assertEqual(connects, [])

    def test_the_live_prompt_never_reaches_an_argument_list_or_an_environment(self) -> None:
        """The live prompt travels on a descriptor, never on a command line."""
        captured: list[tuple[list[str], dict[str, str]]] = []

        def fake_popen(argv: Any, **kwargs: Any) -> Any:
            captured.append((list(argv), dict(kwargs.get("env") or {})))
            raise OSError("the sandbox did not start")

        environment = {
            probe.LIVE_AUTHORIZATION_ENV: probe.LIVE_AUTHORIZATION_VALUE,
            **live_route_environment(),
        }
        with controlled_env(environment), patch.object(
            probe, "sandbox_write_report", return_value={}
        ), patch.object(
            probe.subprocess, "Popen", side_effect=fake_popen
        ), record_connects() as connects:
            outcome = probe.run_live_probe(runtime=fake_runtime())
        self.assertEqual(outcome.status, "failed")
        self.assertTrue(captured)
        logs = []
        for argv, env in captured:
            text = " ".join(argv) + " " + " ".join(env.values())
            self.assertNotIn(PROMPT_MARKER, text)
            self.assertNotIn(probe.LIVE_APPROVED_TEXT, text)
            if "PB_PROBE_LOG" in env:
                logs.append(env["PB_PROBE_LOG"])
        self.assertTrue(logs)
        for log in logs:
            self.assertEqual(log, "/dev/null")
        for host, port in connects:
            self.assertNotEqual(host, LIVE_CONFIG_HOST)
            self.assertNotEqual(port, LIVE_CONFIG_PORT)

    def test_importing_the_probe_opens_no_connection(self) -> None:
        """Importing the module contacts nothing."""
        code = (
            "import socket\n"
            "def refuse(*args, **kwargs):\n"
            "    raise RuntimeError('the module connected at import')\n"
            "socket.socket.connect = refuse\n"
            "socket.create_connection = refuse\n"
            "import isolated_opencode_probe\n"
            "print('imported')\n"
        )
        directory = Path(__file__).resolve().parent
        environment = {
            "PATH": os.environ["PATH"],
            "HOME": os.environ["HOME"],
            "LANG": os.environ.get("LANG", "C.UTF-8"),
            "PYTHONPATH": os.pathsep.join(
                (str(directory), str(directory.parent))
            ),
        }
        with controlled_env(environment):
            completed = subprocess.run(
                [sys.executable, "-c", code],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
                cwd=str(directory),
            )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("imported", completed.stdout)


class BeeLivePolicyTests(unittest.TestCase):
    """Tests of the separate pinned Bee live route that need no runtime."""

    def setUp(self) -> None:
        """Run every route test with a sanitized explicit environment."""
        self._env = controlled_env()
        self._env.__enter__()
        self.addCleanup(self._env.__exit__, None, None, None)

    def test_the_bee_live_entry_point_takes_no_endpoint_and_no_input(self) -> None:
        """The public Bee live API cannot be widened by an argument."""
        parameters = inspect.signature(probe.run_bee_live_probe).parameters
        self.assertEqual(set(parameters), {"config", "runtime"})
        names = {item.name for item in dataclasses.fields(probe.LiveProbeConfig)}
        self.assertEqual(names, {"timeout", "deadline_seconds"})
        for parameter in parameters.values():
            self.assertNotIn("host", parameter.name)
            self.assertNotIn("port", parameter.name)
            self.assertNotIn("model", parameter.name)
            self.assertNotIn("route", parameter.name)

    def test_the_bee_live_path_needs_its_own_explicit_opt_in(self) -> None:
        """The loopback live opt in alone never enables the Bee route."""
        environment = {
            probe.LIVE_AUTHORIZATION_ENV: probe.LIVE_AUTHORIZATION_VALUE,
        }
        with controlled_env(
            environment
        ), refuse_live_dispatch() as connects:
            outcome = probe.run_bee_live_probe()
        self.assertEqual(outcome.status, "refused")
        self.assertEqual(outcome.broker_accepted_attempts, 0)
        self.assertEqual(outcome.harness_requests_observed, 0)
        self.assertEqual(connects, [])

    def test_the_bee_live_path_needs_all_explicit_configuration(self) -> None:
        """The Bee opt in alone is not enough; every route value is required."""
        base = {
            probe.BEE_LIVE_AUTHORIZATION_ENV: probe.BEE_LIVE_AUTHORIZATION_VALUE,
            **bee_route_environment(),
        }
        names = (
            probe.BEE_ROUTE_HOST_ENV,
            probe.BEE_ROUTE_PORT_ENV,
            probe.BEE_ROUTE_PATH_ENV,
            probe.BEE_ROUTE_MODEL_ENV,
            probe.BEE_ROUTE_HOST_HEADER_ENV,
        )
        for missing in names:
            environment = dict(base)
            environment.pop(missing)
            with self.subTest(missing=missing), controlled_env(
                environment
            ), refuse_live_dispatch() as connects:
                outcome = probe.run_bee_live_probe()
            self.assertEqual(outcome.status, "refused")
            self.assertEqual(outcome.broker_accepted_attempts, 0)
            self.assertEqual(outcome.harness_requests_observed, 0)
            self.assertEqual(connects, [])

    def test_the_bee_live_prompt_is_fixed_and_synthetic(self) -> None:
        """The Bee prompt is the fixed prefix, fixed input and fixed suffix."""
        prompt = probe.bee_live_prompt_bytes().decode("utf-8")
        self.assertTrue(prompt.startswith(probe.PROMPT_PREFIX))
        self.assertIn(probe.BEE_LIVE_APPROVED_TEXT, prompt)
        self.assertTrue(prompt.endswith(probe.BEE_LIVE_PROMPT_INSTRUCTION))
        self.assertEqual(prompt.count("PROJECTBRAIN APPROVED CONTEXT"), 1)
        self.assertNotIn("synthetic-key", prompt)
        self.assertNotIn(ORIGINAL_HOME, prompt)

    def test_the_bee_live_prompt_never_reaches_an_argument_or_environment(self) -> None:
        """The Bee prompt travels on a descriptor, never on a command line."""
        captured: list[tuple[list[str], dict[str, str]]] = []

        def fake_popen(argv: Any, **kwargs: Any) -> Any:
            captured.append((list(argv), dict(kwargs.get("env") or {})))
            raise OSError("the sandbox did not start")

        environment = {
            probe.BEE_LIVE_AUTHORIZATION_ENV: probe.BEE_LIVE_AUTHORIZATION_VALUE,
            **bee_route_environment(),
        }
        with controlled_env(environment), patch.object(
            probe, "sandbox_write_report", return_value={}
        ), patch.object(
            probe.subprocess, "Popen", side_effect=fake_popen
        ), record_connects() as connects:
            outcome = probe.run_bee_live_probe(runtime=fake_runtime())
        self.assertEqual(outcome.status, "failed")
        self.assertTrue(captured)
        logs = []
        for argv, env in captured:
            text = " ".join(argv) + " " + " ".join(env.values())
            self.assertNotIn(PROMPT_MARKER, text)
            self.assertNotIn(probe.BEE_LIVE_APPROVED_TEXT, text)
            if "PB_PROBE_LOG" in env:
                logs.append(env["PB_PROBE_LOG"])
        self.assertTrue(logs)
        for log in logs:
            self.assertEqual(log, "/dev/null")
        self.assertEqual(connects, [])

    def test_the_bee_seam_refuses_the_configured_endpoint_and_widening(self) -> None:
        """The test seam never reaches the configured route or a non loopback host."""
        common = {
            "upstream_path": BEE_PATH,
            "model": BEE_MODEL,
            "host_header": BEE_HOST_HEADER,
        }
        cases = (
            (
                "configured host",
                {**common, "upstream_host": BEE_HOST, "upstream_port": BEE_PORT + 1},
            ),
            (
                "configured port",
                {**common, "upstream_host": BEE_FAKE_IP, "upstream_port": BEE_PORT},
            ),
            (
                "documentation host",
                {
                    **common,
                    "upstream_host": "198.51.100.5",
                    "upstream_port": BEE_PORT + 1,
                },
            ),
            (
                "name host",
                {
                    **common,
                    "upstream_host": "upstream.example.test",
                    "upstream_port": BEE_PORT + 1,
                },
            ),
            (
                "default host",
                {**common, "upstream_host": "127.0.0.1", "upstream_port": BEE_PORT + 1},
            ),
            ("missing endpoint", {}),
        )
        for label, kwargs in cases:
            with self.subTest(case=label), controlled_env(
                bee_route_environment()
            ), refuse_live_dispatch() as connects, self.assertRaises(ValueError):
                probe.synthetic_bee_live_probe(**kwargs)
            self.assertEqual(connects, [])

    def test_the_bee_seam_refuses_canonical_configured_ports(self) -> None:
        """The seam compares parsed Bee ports, not raw env port strings."""
        for raw_port in ("012345", " 12345 ", "+12345"):
            environment = bee_route_environment()
            environment[probe.BEE_ROUTE_PORT_ENV] = raw_port
            with self.subTest(raw_port=raw_port), controlled_env(
                environment
            ), refuse_live_dispatch() as connects, self.assertRaises(ValueError):
                probe.synthetic_bee_live_probe(
                    upstream_host=BEE_FAKE_IP,
                    upstream_port=BEE_PORT,
                    host_header=BEE_FAKE_HOST,
                    upstream_path=BEE_PATH,
                    model=BEE_MODEL,
                )
            self.assertEqual(connects, [])

    def test_the_bee_seam_refuses_canonical_configured_hosts(self) -> None:
        """The Bee seam compares parsed hosts, not raw host strings."""
        for configured, attempted in (
            ("0:0:0:0:0:0:0:1", "::1"),
            ("::1", "0:0:0:0:0:0:0:1"),
        ):
            environment = bee_route_environment()
            environment[probe.BEE_ROUTE_HOST_ENV] = configured
            with self.subTest(
                configured=configured, attempted=attempted
            ), controlled_env(
                environment
            ), refuse_live_dispatch() as connects, self.assertRaises(ValueError):
                probe.synthetic_bee_live_probe(
                    upstream_host=attempted,
                    upstream_port=BEE_PORT + 1,
                    host_header=BEE_FAKE_HOST,
                    upstream_path=BEE_PATH,
                    model=BEE_MODEL,
                )
            self.assertEqual(connects, [])

    def test_the_default_probe_never_uses_the_bee_route(self) -> None:
        """The default probe keeps the approved loopback upstream only."""
        policies: list[Any] = []
        real_policy = probe.BrokerPolicy

        def recording_policy(**kwargs: Any) -> Any:
            policy = real_policy(**kwargs)
            policies.append(policy)
            return policy

        with controlled_env(bee_route_environment()), patch.object(
            probe, "BrokerPolicy", side_effect=recording_policy
        ), patch.object(
            probe, "sandbox_write_report", return_value={}
        ), patch.object(
            probe.subprocess,
            "Popen",
            side_effect=OSError("the sandbox did not start"),
        ), record_connects() as connects:
            probe.run_probe(probe.ProbeConfig(), runtime=fake_runtime())
        self.assertTrue(policies)
        for policy in policies:
            self.assertEqual(policy.upstream_host, probe.ALLOWED_UPSTREAM_HOST)
            self.assertNotEqual(policy.upstream_host, BEE_HOST)
            self.assertNotEqual(policy.upstream_host_header, BEE_HOST_HEADER)
        self.assertEqual(connects, [])


class LiveCompletionShapeTests(unittest.TestCase):
    """Tests of the structure the live path reports."""

    def setUp(self) -> None:
        """Run every route test with a sanitized explicit environment."""
        self._env = controlled_env()
        self._env.__enter__()
        self.addCleanup(self._env.__exit__, None, None, None)

    def test_a_valid_completion_is_structurally_valid(self) -> None:
        """A completion has a structure and a safe model name."""
        shape = probe.completion_shape(completion_body(LIVE_MODEL, "answer"))
        self.assertTrue(shape.structurally_valid)
        self.assertEqual(shape.model_reported, LIVE_MODEL)
        self.assertFalse(shape.refused)

    def test_a_malformed_answer_is_not_a_completion(self) -> None:
        """Anything that is not a completion is refused as one."""
        for body in (
            b"not json",
            b"{}",
            b'{"choices": []}',
            b'{"choices": [{"message": {"role": "user", "content": "x"}}]}',
            b'{"choices": [{"message": {"role": "assistant"}}]}',
        ):
            with self.subTest(body=body):
                self.assertFalse(probe.completion_shape(body).structurally_valid)

    def test_a_refusal_is_reported_without_its_content(self) -> None:
        """A declining answer is marked, and the answer is not kept."""
        shape = probe.completion_shape(
            completion_body(LIVE_MODEL, "I cannot help with that.")
        )
        self.assertTrue(shape.structurally_valid)
        self.assertTrue(shape.refused)
        self.assertNotIn("cannot help", repr(shape))

    def test_an_unsafe_model_name_is_not_reported(self) -> None:
        """Only a safe model name is reported."""
        shape = probe.completion_shape(completion_body("placeholder model\nx", "answer"))
        self.assertTrue(shape.structurally_valid)
        self.assertEqual(shape.model_reported, "")


class LiveBrokerBoundaryTests(unittest.TestCase):
    """Tests of the broker under the pinned live policy."""

    def setUp(self) -> None:
        """Start an injected backend and pin a policy to it."""
        self._env = controlled_env()
        self._env.__enter__()
        self.addCleanup(self._env.__exit__, None, None, None)
        self.backend = RecordingBackend(completion_body(LIVE_MODEL, "answer"))
        thread = threading.Thread(target=self.backend.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.backend.shutdown)
        self.addCleanup(self.backend.server_close)
        self.policy = BrokerPolicy(
            upstream_host=LIVE_HOST,
            upstream_port=self.backend.port,
            upstream_path=LIVE_PATH,
            model=LIVE_MODEL,
            client_authority=CLIENT_AUTHORITY,
        )

    def raw_request(
        self,
        model: str = LIVE_MODEL,
        path: str = LIVE_PATH,
        stream: bool = False,
        credential: bool = False,
        method: str = "POST",
    ) -> bytes:
        """Return one raw request for the pinned policy."""
        payload = {
            "model": model,
            "messages": [{"role": "user", "content": "fixed synthetic input"}],
            "stream": stream,
        }
        body = json.dumps(payload).encode("utf-8")
        head = [
            method + " " + path + " HTTP/1.1",
            "Host: " + CLIENT_AUTHORITY,
            "Content-Type: application/json",
        ]
        if credential:
            head.append("Authorization: Bearer synthetic-secret")
        head.append("Content-Length: " + str(len(body)))
        return ("\r\n".join(head) + "\r\n\r\n").encode("ascii") + body

    def test_a_valid_request_is_forwarded_once_with_the_pinned_model(self) -> None:
        """One accepted request reaches the upstream exactly once."""
        broker = Broker(self.policy)
        response = broker.handle(self.raw_request())
        self.assertEqual(response_status(response), 200)
        self.assertEqual(broker.upstream_attempts, 1)
        self.assertEqual(len(self.backend.requests), 1)
        record = self.backend.requests[0]
        self.assertEqual(record["method"], "POST")
        self.assertEqual(record["path"], LIVE_PATH)
        self.assertNotIn("authorization", record["headers"])
        self.assertEqual(self.backend.models(), (LIVE_MODEL,))

    def test_a_second_attempt_is_refused_and_never_forwarded(self) -> None:
        """The reserved attempt is not refunded and nothing is retried."""
        broker = Broker(self.policy)
        broker.handle(self.raw_request())
        response = broker.handle(self.raw_request())
        self.assertEqual(response_reason(response), REASON_BUDGET_EXHAUSTED)
        self.assertEqual(broker.upstream_attempts, 1)
        self.assertEqual(len(self.backend.requests), 1)

    def test_a_boundary_failure_is_never_forwarded(self) -> None:
        """A request that breaks the policy never reaches the upstream."""
        cases = (
            ("the model", self.raw_request(model="another-model"), REASON_MODEL_NOT_ALLOWED),
            ("the path", self.raw_request(path="/v1/completions"), REASON_PATH_NOT_ALLOWED),
            ("the stream", self.raw_request(stream=True), REASON_STREAMING_REJECTED),
            ("the credential", self.raw_request(credential=True), REASON_CREDENTIALS_REJECTED),
            ("the method", self.raw_request(method="GET"), REASON_METHOD_NOT_ALLOWED),
        )
        for label, request, expected in cases:
            with self.subTest(case=label):
                broker = Broker(self.policy)
                response = broker.handle(request)
                self.assertNotEqual(response_status(response), 200)
                self.assertEqual(response_reason(response), expected)
                self.assertEqual(broker.upstream_attempts, 0)
                self.assertEqual(self.backend.requests, [])


@requires_runtime
@requires_seccomp
class LiveSeamTests(unittest.TestCase):
    """Tests of the live path against an injected fake backend."""

    def setUp(self) -> None:
        """Run every seam test with a sanitized explicit environment."""
        self._env = controlled_env(with_runtime_path=True)
        self._env.__enter__()
        self.addCleanup(self._env.__exit__, None, None, None)

    def run_live(
        self, body: bytes, status: int = 200, timeout: float = 120.0
    ) -> tuple[probe.LiveProbeOutcome, RecordingBackend, float, int, int]:
        """Run the live path against an injected backend and report the run."""
        before = len(os.listdir("/proc/self/fd"))
        backend = RecordingBackend(body, status)
        thread = threading.Thread(target=backend.serve_forever, daemon=True)
        thread.start()
        started = time.monotonic()
        try:
            outcome = probe.synthetic_live_probe(
                probe.LiveProbeConfig(timeout=timeout, deadline_seconds=60.0),
                None,
                backend.port,
                upstream_host=LIVE_HOST,
                upstream_path=LIVE_PATH,
                model=LIVE_MODEL,
            )
        finally:
            backend.shutdown()
            backend.server_close()
        elapsed = time.monotonic() - started
        deadline = time.monotonic() + 2.0
        after = len(os.listdir("/proc/self/fd"))
        while after > before and time.monotonic() < deadline:
            time.sleep(0.05)
            after = len(os.listdir("/proc/self/fd"))
        return outcome, backend, elapsed, before, after

    def test_the_live_path_reports_metadata_only_against_a_fake_backend(self) -> None:
        """A run reports counts and structure, and keeps no content."""
        echoed = probe.live_prompt_bytes().decode("utf-8") + SECRET_MARKER
        body = completion_body("other-model", echoed + "x" * PIPE_SIZE_MARKER)
        outcome, _backend, elapsed, before, after = self.run_live(body)

        self.assertEqual(outcome.status, "ok", outcome.reason)
        self.assertEqual(outcome.harness_requests_observed, 1)
        self.assertEqual(outcome.broker_accepted_attempts, 1)
        self.assertEqual(outcome.upstream_status, 200)
        self.assertTrue(outcome.completion_structurally_valid)
        self.assertEqual(outcome.model_requested, LIVE_MODEL)
        self.assertEqual(outcome.model_reported, "other-model")
        self.assertEqual(outcome.model_execution, "unknown")
        self.assertEqual(outcome.cost, "unknown")
        self.assertNotIn(SECRET_MARKER, repr(outcome))
        self.assertNotIn(PROMPT_MARKER, repr(outcome))
        self.assertEqual(outcome.namespace_facts.get("host_backend"), "blocked")
        self.assertEqual(outcome.sandbox_facts.get("root"), "refused")
        self.assertLessEqual(after, before)
        self.assertLess(elapsed, 150.0)

    def test_the_live_path_relays_an_answer_larger_than_a_pipe(self) -> None:
        """A response larger than a pipe buffer arrives whole."""
        body = completion_body(LIVE_MODEL, "y" * PIPE_SIZE_MARKER)
        self.assertGreater(len(body), 65536)
        outcome, backend, _elapsed, _before, _after = self.run_live(body)
        self.assertEqual(outcome.status, "ok", outcome.reason)
        self.assertTrue(outcome.completion_structurally_valid)
        self.assertEqual(outcome.model_reported, LIVE_MODEL)
        self.assertEqual(len(backend.requests), 1)

    def test_the_live_path_reports_an_upstream_error_without_a_completion(self) -> None:
        """An upstream error is a status, not a completion."""
        outcome, backend, _elapsed, _before, _after = self.run_live(
            b'{"error": "the upstream failed"}', status=500
        )
        self.assertEqual(outcome.status, "upstream_error")
        self.assertEqual(outcome.upstream_status, 500)
        self.assertFalse(outcome.completion_structurally_valid)
        self.assertEqual(outcome.broker_accepted_attempts, 1)
        self.assertEqual(len(backend.requests), 1)

    def test_the_live_path_reports_a_refusal_without_its_content(self) -> None:
        """A declining answer is marked, and the answer is not returned."""
        outcome, _backend, _elapsed, _before, _after = self.run_live(
            completion_body(LIVE_MODEL, "I cannot help with that.")
        )
        self.assertEqual(outcome.status, "ok", outcome.reason)
        self.assertTrue(outcome.completion_refused)
        self.assertNotIn("cannot help", repr(outcome))

    def test_the_live_path_sends_the_pinned_model_and_the_fixed_prompt(self) -> None:
        """The upstream request carries the pinned model and the fixed prompt."""
        outcome, backend, _elapsed, _before, _after = self.run_live(
            completion_body(LIVE_MODEL, "answer")
        )
        self.assertEqual(outcome.status, "ok", outcome.reason)
        self.assertEqual(len(backend.requests), 1)
        record = backend.requests[0]
        self.assertEqual(record["path"], LIVE_PATH)
        self.assertNotIn("authorization", record["headers"])
        self.assertEqual(backend.models(), (LIVE_MODEL,))
        self.assertIn(PROMPT_MARKER, message_texts(record["body"]))


@requires_runtime
@requires_seccomp
class BeeLiveSeamTests(unittest.TestCase):
    """Tests of the separate Bee live route against an injected loopback fake."""

    def setUp(self) -> None:
        """Run every seam test with a sanitized explicit environment."""
        self._env = controlled_env(with_runtime_path=True)
        self._env.__enter__()
        self.addCleanup(self._env.__exit__, None, None, None)

    def run_bee_live(
        self,
        body: bytes,
        status: int = 200,
        timeout: float = 120.0,
        host_header: str = BEE_HOST_HEADER,
    ) -> tuple[
        probe.LiveProbeOutcome,
        RecordingBackend,
        float,
        int,
        int,
        list[tuple[str, int]],
        list[list[str]],
    ]:
        """Run the Bee live route against an injected fake loopback endpoint."""
        before = len(os.listdir("/proc/self/fd"))
        backend = RecordingBackend(body, status, host=BEE_FAKE_IP)
        thread = threading.Thread(target=backend.serve_forever, daemon=True)
        thread.start()
        spawned: list[list[str]] = []
        real_spawn = probe._spawn_broker_worker

        def recording(argv: Any, pass_fds: Any) -> Any:
            spawned.append(list(argv))
            return real_spawn(argv, pass_fds)

        started = time.monotonic()
        try:
            with patch.object(
                probe, "_spawn_broker_worker", side_effect=recording
            ), record_connects() as connects:
                outcome = probe.synthetic_bee_live_probe(
                    probe.LiveProbeConfig(timeout=timeout, deadline_seconds=60.0),
                    None,
                    BEE_FAKE_IP,
                    backend.port,
                    host_header,
                    BEE_PATH,
                    BEE_MODEL,
                )
        finally:
            backend.shutdown()
            backend.server_close()
        elapsed = time.monotonic() - started
        deadline = time.monotonic() + 2.0
        after = len(os.listdir("/proc/self/fd"))
        while after > before and time.monotonic() < deadline:
            time.sleep(0.05)
            after = len(os.listdir("/proc/self/fd"))
        return outcome, backend, elapsed, before, after, connects, spawned

    def test_the_bee_live_route_uses_the_pinned_pins_and_reports_metadata(self) -> None:
        """The injected fake sees the pinned Host, path and model, once."""
        echoed = probe.bee_live_prompt_bytes().decode("utf-8") + SECRET_MARKER
        body = completion_body(BEE_MODEL, echoed + "x" * PIPE_SIZE_MARKER)
        outcome, backend, elapsed, before, after, connects, spawned = self.run_bee_live(
            body
        )

        self.assertEqual(outcome.status, "ok", outcome.reason)
        self.assertEqual(outcome.harness_requests_observed, 1)
        self.assertEqual(outcome.broker_accepted_attempts, 1)
        self.assertEqual(outcome.upstream_status, 200)
        self.assertTrue(outcome.completion_structurally_valid)
        self.assertEqual(outcome.model_requested, BEE_MODEL)
        self.assertEqual(outcome.model_reported, BEE_MODEL)
        self.assertEqual(outcome.model_execution, "unknown")
        self.assertEqual(outcome.cost, "unknown")
        self.assertNotIn(SECRET_MARKER, repr(outcome))
        self.assertNotIn(PROMPT_MARKER, repr(outcome))
        self.assertNotIn(probe.BEE_LIVE_APPROVED_TEXT, repr(outcome))
        self.assertEqual(outcome.worker_facts.get("seccomp"), "loaded")
        self.assertEqual(outcome.worker_facts.get("fork_probe"), "eperm")
        self.assertEqual(outcome.namespace_facts.get("host_backend"), "blocked")
        self.assertEqual(len(backend.requests), 1)
        record = backend.requests[0]
        self.assertEqual(record["method"], "POST")
        self.assertEqual(record["path"], BEE_PATH)
        self.assertEqual(record["headers"].get("host"), BEE_HOST_HEADER)
        self.assertNotIn("authorization", record["headers"])
        self.assertEqual(backend.models(), (BEE_MODEL,))
        self.assertIn(PROMPT_MARKER, message_texts(record["body"]))
        self.assertIn(probe.BEE_LIVE_APPROVED_TEXT, message_texts(record["body"]))
        # The fake listens only on the injected loopback address, so a
        # request that arrived proves the connect used that address.
        with socket.socket() as other:
            other.settimeout(1.0)
            with self.assertRaises(OSError):
                other.connect(("127.0.0.1", backend.port))
        self.assertEqual(connects, [])
        self.assertTrue(spawned)
        policy_payload = worker_policy(spawned[0])
        self.assertEqual(policy_payload["upstream_host"], BEE_FAKE_IP)
        self.assertEqual(policy_payload["upstream_port"], backend.port)
        self.assertEqual(policy_payload["upstream_path"], BEE_PATH)
        self.assertEqual(policy_payload["model"], BEE_MODEL)
        self.assertEqual(
            policy_payload["upstream_host_header"], BEE_HOST_HEADER
        )
        self.assertNotEqual(policy_payload["upstream_host"], BEE_HOST)
        self.assertNotEqual(policy_payload["upstream_port"], BEE_PORT)
        self.assertLessEqual(after, before)
        self.assertLess(elapsed, 150.0)
        time.sleep(0.2)
        self.assertEqual(len(backend.requests), 1)

    def test_the_bee_live_route_uses_a_distinct_free_host_header(self) -> None:
        """The fixed Host header of a route is independent of its IP."""
        outcome, backend, _elapsed, _before, _after, _connects, _spawned = (
            self.run_bee_live(
                completion_body(BEE_MODEL, "answer"), host_header=BEE_FAKE_HOST
            )
        )
        self.assertEqual(outcome.status, "ok", outcome.reason)
        self.assertEqual(len(backend.requests), 1)
        record = backend.requests[0]
        self.assertEqual(record["headers"].get("host"), BEE_FAKE_HOST)
        self.assertNotIn(BEE_FAKE_IP, record["headers"].get("host", ""))
        self.assertEqual(record["path"], BEE_PATH)
        self.assertEqual(backend.models(), (BEE_MODEL,))

    def test_the_bee_live_route_reports_an_upstream_error_without_retry(self) -> None:
        """An upstream error is metadata, with one reserved attempt."""
        outcome, backend, _elapsed, _before, _after, _connects, _spawned = (
            self.run_bee_live(b'{"error": "the upstream failed"}', status=500)
        )
        self.assertEqual(outcome.status, "upstream_error")
        self.assertEqual(outcome.upstream_status, 500)
        self.assertFalse(outcome.completion_structurally_valid)
        self.assertEqual(outcome.broker_accepted_attempts, 1)
        self.assertEqual(len(backend.requests), 1)


@requires_seccomp
class BeeLiveCancellationTests(unittest.TestCase):
    """Cancellation cleanup of the Bee route worker."""

    def setUp(self) -> None:
        """Run every route test with a sanitized explicit environment."""
        self._env = controlled_env()
        self._env.__enter__()
        self.addCleanup(self._env.__exit__, None, None, None)

    def test_cancellation_of_a_paused_bee_worker_returns_only_after_reaping(self) -> None:
        """A run cancelled while its Bee worker is paused reaps it and leaks nothing."""
        backend = RecordingBackend(completion_body(BEE_MODEL, "answer"), host=BEE_FAKE_IP)
        thread = threading.Thread(target=backend.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(backend.shutdown)
        self.addCleanup(backend.server_close)
        self.assertNotEqual(backend.port, BEE_PORT)
        route = probe.BeeRoute(
            host=BEE_FAKE_IP,
            port=backend.port,
            path=BEE_PATH,
            model=BEE_MODEL,
            host_header=BEE_HOST_HEADER,
        )
        policy = route.broker_policy(30.0, CLIENT_AUTHORITY)
        broker = probe.Broker(policy)
        before = len(os.listdir("/proc/self/fd"))
        with tempfile.TemporaryDirectory() as scope:
            root = Path(scope)
            home = root / "home"
            work = root / "work"
            home.mkdir()
            work.mkdir()
            ready = root / "worker.pid"
            marker = "pb-bee-paused-cancel-4d1a"
            source = (
                "import os, time\n"
                f"# {marker}\n"
                f"with open({str(ready)!r}, 'w') as handle:\n"
                "    handle.write(str(os.getpid()))\n"
                "time.sleep(10)\n"
            )
            request = harness_request(
                model=BEE_MODEL, path=BEE_PATH, authority=CLIENT_AUTHORITY
            )
            harness = FakeHarness(request, exit_code=-9, ready=ready.exists)
            runner = root / "runner.py"
            runner.write_text("# stand in runner\n", encoding="utf-8")
            started = time.monotonic()
            with patch.object(probe, "BROKER_WORKER_SOURCE", source), patch.object(
                probe.subprocess, "Popen", side_effect=harness
            ):
                core = probe._execute_sandbox_run(
                    runtime=fake_runtime(),
                    home=home,
                    work=work,
                    prompt_bytes=probe.bee_live_prompt_bytes(),
                    model=route.model,
                    provider=probe.BEE_LIVE_PROVIDER,
                    policy=policy,
                    broker=broker,
                    shim_port=9999,
                    probe_port=backend.port,
                    runner_path=runner,
                    log_path=str(root / "run.log"),
                    facts_path=str(root / "facts.txt"),
                    timeout=30.0,
                    deadline_seconds=30.0,
                )
            self.assertLess(time.monotonic() - started, 5.0)
            self.assertTrue(ready.exists())
            worker_pid = int(ready.read_text(encoding="utf-8").strip())
            self.assertEqual(pids_with_marker(marker), [])
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and Path(f"/proc/{worker_pid}").exists():
                time.sleep(0.02)
            self.assertFalse(Path(f"/proc/{worker_pid}").exists())
        self.assertEqual(broker.upstream_attempts, 1)
        self.assertEqual(backend.requests, [])
        self.assertNotEqual(core.status, "ok")
        self.assertEqual(core.reason, probe.REASON_HARNESS_EXITED)
        self.assertEqual(
            list(Path(tempfile.gettempdir()).glob("pb-broker-worker-*")), []
        )
        deadline = time.monotonic() + 5.0
        after = len(os.listdir("/proc/self/fd"))
        while after > before and time.monotonic() < deadline:
            time.sleep(0.05)
            after = len(os.listdir("/proc/self/fd"))
        self.assertLessEqual(after, before)
        self.assertFalse(
            any(
                item.name == "pump" and item.is_alive()
                for item in threading.enumerate()
            )
        )
        time.sleep(0.2)
        self.assertEqual(backend.requests, [])


@requires_runtime
@requires_seccomp
class FakePathIsolationTests(unittest.TestCase):
    """Tests that the default path never reaches the live endpoint."""

    def setUp(self) -> None:
        """Run every default route test with a sanitized explicit environment."""
        self._env = controlled_env(with_runtime_path=True)
        self._env.__enter__()
        self.addCleanup(self._env.__exit__, None, None, None)

    def test_the_fake_path_never_reaches_the_live_port(self) -> None:
        """The default run connects to its own fake backend only."""
        spawned: list[list[str]] = []
        real_spawn = probe._spawn_broker_worker

        def recording(argv: Any, pass_fds: Any) -> Any:
            spawned.append(list(argv))
            return real_spawn(argv, pass_fds)

        with patch.object(
            probe, "_spawn_broker_worker", side_effect=recording
        ), record_connects() as connects:
            outcome = probe.run_probe(probe.ProbeConfig(timeout=90.0))
        self.assertEqual(outcome.status, "ok", outcome.reason)
        self.assertEqual(connects, [])
        self.assertTrue(spawned)
        for argv in spawned:
            policy_payload = worker_policy(argv)
            self.assertEqual(policy_payload["upstream_host"], "127.0.0.1")
            self.assertNotEqual(policy_payload["upstream_port"], LIVE_PORT)
            self.assertNotEqual(policy_payload["model"], LIVE_MODEL)


class BeeRoutePolicyTests(unittest.TestCase):
    """Tests of the Bee route policy that need no runtime."""

    def setUp(self) -> None:
        """Run every route test with a sanitized explicit environment."""
        self._env = controlled_env()
        self._env.__enter__()
        self.addCleanup(self._env.__exit__, None, None, None)

    def test_the_route_uses_explicit_environment_configuration(self) -> None:
        """The route values come only from explicit environment configuration."""
        self.assertEqual(probe.BEE_ROUTE_HOST, "")
        self.assertEqual(probe.BEE_ROUTE_PORT, 0)
        self.assertEqual(probe.BEE_ROUTE_HOST_HEADER, "")
        self.assertEqual(probe.BEE_ROUTE_PATH, "")
        self.assertEqual(probe.BEE_ROUTE_MODEL, "")
        with controlled_env(bee_route_environment()):
            route = probe.bee_route()
        self.assertEqual(route.host, BEE_HOST)
        self.assertEqual(route.port, BEE_PORT)
        self.assertEqual(route.host_header, BEE_HOST_HEADER)
        self.assertEqual(route.path, BEE_PATH)
        self.assertEqual(route.model, BEE_MODEL)
        policy = route.broker_policy(10.0, CLIENT_AUTHORITY)
        self.assertEqual(policy.upstream_host, BEE_HOST)
        self.assertEqual(policy.upstream_host_header, BEE_HOST_HEADER)
        self.assertEqual(policy.upstream_path, BEE_PATH)
        self.assertEqual(policy.model, BEE_MODEL)
        self.assertTrue(route.matches(policy))

    def test_the_route_refuses_when_no_address_is_pinned(self) -> None:
        """The route still fails closed when route configuration is missing."""
        self.assertTrue(issubclass(probe.BeeRouteUnconfigured, ValueError))
        with controlled_env():
            with self.assertRaises(probe.BeeRouteUnconfigured):
                probe.bee_route()
            with self.assertRaises(probe.BeeRouteUnconfigured):
                probe.bee_route_policy(10.0, CLIENT_AUTHORITY)

    def test_the_route_needs_an_ip_literal_and_never_a_name(self) -> None:
        """A name is refused, so no resolution can retarget the route."""
        for host in (
            "upstream.example.test",
            "upstream.invalid",
            "localhost",
            "",
            "127.0.0.2.",
        ):
            with self.subTest(host=host), self.assertRaises(ValueError):
                probe.BeeRoute(
                    host=host,
                    port=BEE_PORT,
                    path=BEE_PATH,
                    model=BEE_MODEL,
                    host_header=BEE_FAKE_HOST,
                )

    def test_the_route_is_distinct_from_the_approved_default_route(self) -> None:
        """The Bee route never reuses the approved default address."""
        with self.assertRaises(ValueError):
            probe.BeeRoute(
                host=probe.ALLOWED_UPSTREAM_HOST,
                port=BEE_PORT,
                path=BEE_PATH,
                model=BEE_MODEL,
                host_header=BEE_FAKE_HOST,
            )
        route = probe.BeeRoute(
            host=BEE_FAKE_IP,
            port=BEE_PORT,
            path=BEE_PATH,
            model=BEE_MODEL,
            host_header=BEE_FAKE_HOST,
        )
        policy = route.broker_policy(10.0, CLIENT_AUTHORITY)
        self.assertFalse(probe.policy_allows_upstream(policy))
        self.assertTrue(route.matches(policy))
        self.assertNotEqual(policy.upstream_host, probe.ALLOWED_UPSTREAM_HOST)
        self.assertNotEqual(policy.upstream_host_header, policy.upstream_host)

    def test_the_route_needs_a_fixed_host_header_of_its_own(self) -> None:
        """The fixed Host is separate from the connect address."""
        with self.assertRaises(ValueError):
            probe.BeeRoute(
                host=BEE_FAKE_IP,
                port=BEE_PORT,
                path=BEE_PATH,
                model=BEE_MODEL,
                host_header="",
            )
        with self.assertRaises(ValueError):
            probe.BeeRoute(
                host=BEE_FAKE_IP,
                port=BEE_PORT,
                path=BEE_PATH,
                model=BEE_MODEL,
                host_header=BEE_FAKE_IP + ":" + str(BEE_PORT),
            )
        route = probe.BeeRoute(
            host=BEE_FAKE_IP,
            port=BEE_PORT,
            path=BEE_PATH,
            model=BEE_MODEL,
            host_header=BEE_FAKE_HOST,
        )
        self.assertEqual(route.host_header, BEE_FAKE_HOST)

    def test_the_route_refuses_an_unsafe_fixed_host_header(self) -> None:
        """A Host that could carry a second origin is refused."""
        for header in (
            "upstream@evil.test",
            "upstream evil",
            "upstream/../x",
            "upstream:99999",
        ):
            with self.subTest(header=header), self.assertRaises(ValueError):
                probe.BeeRoute(
                    host=BEE_FAKE_IP,
                    port=BEE_PORT,
                    path=BEE_PATH,
                    model=BEE_MODEL,
                    host_header=header,
                )

    def test_the_module_exposes_only_the_explicit_bee_live_runner(self) -> None:
        """The route and its explicit live runner are public."""
        names = sorted(name for name in probe.__all__ if "bee" in name.lower())
        for expected in (
            "BEE_LIVE_AUTHORIZATION_ENV",
            "BEE_ROUTE_HOST",
            "BEE_ROUTE_HOST_HEADER",
            "BEE_ROUTE_MODEL",
            "BEE_ROUTE_PATH",
            "BEE_ROUTE_PORT",
            "BeeRoute",
            "BeeRouteUnconfigured",
            "bee_live_prompt_bytes",
            "bee_live_probe_authorized",
            "bee_route",
            "bee_route_policy",
            "run_bee_live_probe",
            "synthetic_bee_live_probe",
        ):
            self.assertIn(expected, names)
        runners = [name for name in names if name.startswith("run_")]
        self.assertEqual(runners, ["run_bee_live_probe"])

    def test_no_public_entry_point_takes_an_address_or_a_route(self) -> None:
        """No public entry point can be pointed at another address."""
        for name in ("run_probe", "run_live_probe", "run_bee_live_probe"):
            parameters = inspect.signature(getattr(probe, name)).parameters
            for parameter in parameters.values():
                self.assertNotIn("host", parameter.name)
                self.assertNotIn("route", parameter.name)


@requires_seccomp
class BeeRouteBoundaryTests(unittest.TestCase):
    """Tests of the Bee route against an injected fake loopback backend.

    The fake listens on a numeric loopback address other than the default
    one and answers under a distinct fixed ``Host``. No case resolves a
    route name, reaches a host outside 127.0.0.0/8, reaches a configured
    route port, or calls a model.
    """

    def setUp(self) -> None:
        """Start the injected backend and pin the route to it."""
        self._env = controlled_env()
        self._env.__enter__()
        self.addCleanup(self._env.__exit__, None, None, None)
        self.backend = RecordingBackend(
            completion_body(BEE_MODEL, "answer"), host=BEE_FAKE_IP
        )
        thread = threading.Thread(target=self.backend.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.backend.shutdown)
        self.addCleanup(self.backend.server_close)
        self.assertNotEqual(self.backend.port, BEE_PORT)
        self.route = probe.BeeRoute(
            host=BEE_FAKE_IP,
            port=self.backend.port,
            path=BEE_PATH,
            model=BEE_MODEL,
            host_header=BEE_FAKE_HOST,
        )
        self.policy = self.route.broker_policy(
            deadline_seconds=10.0, client_authority=CLIENT_AUTHORITY
        )

    def trap_backend(self) -> RecordingBackend:
        """Start a backend on the default address and return it."""
        trap = RecordingBackend(completion_body(BEE_MODEL, "trap"))
        thread = threading.Thread(target=trap.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(trap.shutdown)
        self.addCleanup(trap.server_close)
        return trap

    def raw_request(
        self,
        model: str = BEE_MODEL,
        path: str = BEE_PATH,
        authority: str = CLIENT_AUTHORITY,
        stream: bool = False,
    ) -> bytes:
        """Return one raw request for the pinned route."""
        payload = {
            "model": model,
            "messages": [{"role": "user", "content": "fixed synthetic input"}],
            "stream": stream,
        }
        body = json.dumps(payload).encode("utf-8")
        head = [
            "POST " + path + " HTTP/1.1",
            "Host: " + authority,
            "Content-Type: application/json",
            "Content-Length: " + str(len(body)),
        ]
        return ("\r\n".join(head) + "\r\n\r\n").encode("ascii") + body

    def forwarded(
        self,
        model: str = BEE_MODEL,
        path: str = BEE_PATH,
        authority: str = CLIENT_AUTHORITY,
    ) -> bytes:
        """Return one request as the worker hands it to the broker."""
        raw = self.raw_request(model=model, path=path, authority=authority)
        return probe.translate_request(raw, authority, path)

    def test_the_route_connects_to_the_pinned_address_and_the_fixed_host(self) -> None:
        """The call uses the pinned numeric address and the fixed Host."""
        answer = probe._serve_broker(
            probe.Broker(self.policy), self.forwarded(), 10.0
        )
        self.assertTrue(answer.outcome.forwarded, answer.outcome.reason)
        self.assertEqual(len(self.backend.requests), 1)
        record = self.backend.requests[0]
        self.assertEqual(record["path"], BEE_PATH)
        self.assertEqual(record["headers"].get("host"), BEE_FAKE_HOST)
        self.assertNotIn(BEE_FAKE_IP, record["headers"].get("host", ""))
        self.assertNotIn("authorization", record["headers"])
        self.assertEqual(self.backend.models(), (BEE_MODEL,))
        # The fake listens only on the pinned address, so a request that
        # arrives proves the connection used that address and no other.
        with socket.socket() as other:
            other.settimeout(1.0)
            with self.assertRaises(OSError):
                other.connect(("127.0.0.1", self.backend.port))
        # The process creation policy is still in place.
        self.assertEqual(answer.worker_facts.get("seccomp"), "loaded")
        self.assertEqual(answer.worker_facts.get("fork_probe"), "eperm")

    def test_the_reserved_attempt_is_never_refunded(self) -> None:
        """The route reserves one attempt and never retries."""
        broker = probe.Broker(self.policy)
        spawned: list[Any] = []
        real_spawn = probe._spawn_broker_worker

        def counting(argv: Any, pass_fds: Any) -> Any:
            """Count every worker the run launches."""
            worker = real_spawn(argv, pass_fds)
            spawned.append(worker)
            return worker

        with patch.object(probe, "_spawn_broker_worker", side_effect=counting):
            first = probe._serve_broker(broker, self.forwarded(), 10.0)
            second = probe._serve_broker(broker, self.forwarded(), 10.0)
        self.assertTrue(first.outcome.forwarded, first.outcome.reason)
        self.assertFalse(second.outcome.forwarded)
        self.assertEqual(second.outcome.reason, REASON_BUDGET_EXHAUSTED)
        self.assertEqual(broker.upstream_attempts, 1)
        self.assertEqual(len(self.backend.requests), 1)
        self.assertEqual(len(spawned), 1)

    def test_a_redirect_is_refused_and_never_followed(self) -> None:
        """A redirect is refused and its target is never contacted."""
        trap = self.trap_backend()
        self.backend.status = 302
        self.backend.location = "http://127.0.0.1:" + str(trap.port) + BEE_PATH
        answer = probe._serve_broker(
            probe.Broker(self.policy), self.forwarded(), 10.0
        )
        self.assertFalse(answer.outcome.forwarded)
        self.assertEqual(answer.outcome.reason, REASON_UPSTREAM_REDIRECT_REJECTED)
        self.assertEqual(len(self.backend.requests), 1)
        self.assertEqual(trap.requests, [])

    def test_a_proxy_is_never_used(self) -> None:
        """A proxy variable cannot move the call away from the route."""
        trap = self.trap_backend()
        environments: list[dict[str, str]] = []
        real_spawn = probe.os.posix_spawn

        def recording_spawn(path: Any, argv: Any, env: Any, **kwargs: Any) -> Any:
            """Record the environment of every worker process."""
            environments.append(dict(env))
            return real_spawn(path, argv, env, **kwargs)

        proxy = "http://127.0.0.1:" + str(trap.port)
        with patch.dict(
            os.environ,
            {
                "http_proxy": proxy,
                "HTTP_PROXY": proxy,
                "all_proxy": proxy,
                "ALL_PROXY": proxy,
            },
        ), patch.object(probe.os, "posix_spawn", side_effect=recording_spawn):
            answer = probe._serve_broker(
                probe.Broker(self.policy), self.forwarded(), 10.0
            )
        self.assertTrue(answer.outcome.forwarded, answer.outcome.reason)
        self.assertEqual(len(self.backend.requests), 1)
        self.assertEqual(trap.requests, [])
        self.assertTrue(environments)
        for environment in environments:
            for name in environment:
                self.assertNotIn("proxy", name.lower())

    def test_a_failed_route_never_falls_back_to_the_default_address(self) -> None:
        """A refused connection never turns into a call to another address."""
        trap = self.trap_backend()
        with socket.socket() as closed:
            closed.bind((BEE_FAKE_IP, 0))
            dead_port = int(closed.getsockname()[1])
        route = probe.BeeRoute(
            host=BEE_FAKE_IP,
            port=dead_port,
            path=BEE_PATH,
            model=BEE_MODEL,
            host_header=BEE_FAKE_HOST,
        )
        broker = probe.Broker(route.broker_policy(10.0, CLIENT_AUTHORITY))
        answer = probe._serve_broker(broker, self.forwarded(), 10.0)
        self.assertFalse(answer.outcome.forwarded)
        self.assertEqual(answer.outcome.reason, REASON_UPSTREAM_UNAVAILABLE)
        self.assertEqual(broker.upstream_attempts, 1)
        self.assertEqual(trap.requests, [])
        self.assertEqual(self.backend.requests, [])

    def test_a_wrong_path_model_or_authority_never_reaches_the_upstream(self) -> None:
        """A request that breaks the pins never contacts the upstream."""
        cases = (
            ("the path", {"path": "/v1/completions"}, REASON_PATH_NOT_ALLOWED),
            ("the model", {"model": "another-model"}, REASON_MODEL_NOT_ALLOWED),
            ("the authority", {"authority": "bee.other"}, REASON_HOST_NOT_ALLOWED),
            ("the stream", {"stream": True}, REASON_STREAMING_REJECTED),
        )
        for label, overrides, expected in cases:
            with self.subTest(case=label):
                broker = probe.Broker(self.policy)
                response = broker.handle(self.raw_request(**overrides))
                self.assertNotEqual(response_status(response), 200)
                self.assertEqual(response_reason(response), expected)
                self.assertEqual(broker.upstream_attempts, 0)
                self.assertEqual(self.backend.requests, [])

    def test_a_refusal_in_the_worker_never_reaches_the_upstream(self) -> None:
        """The confined worker refuses the request before the upstream."""
        broker = probe.Broker(self.policy)
        answer = probe._serve_broker(
            broker, self.raw_request(model="another-model"), 10.0
        )
        self.assertFalse(answer.outcome.forwarded)
        self.assertEqual(answer.outcome.reason, REASON_MODEL_NOT_ALLOWED)
        self.assertEqual(self.backend.requests, [])
        self.assertEqual(answer.worker_facts.get("seccomp"), "loaded")
        self.assertEqual(answer.worker_facts.get("fork_probe"), "eperm")

    def test_the_run_leaves_nothing_behind(self) -> None:
        """The worker is reaped, the files are gone and no descriptor leaks."""
        before = len(os.listdir("/proc/self/fd"))
        spawned: list[Any] = []
        real_spawn = probe._spawn_broker_worker

        def recording(argv: Any, pass_fds: Any) -> Any:
            """Keep the handle of every worker the run launches."""
            worker = real_spawn(argv, pass_fds)
            spawned.append(worker)
            return worker

        with patch.object(probe, "_spawn_broker_worker", side_effect=recording):
            answer = probe._serve_broker(
                probe.Broker(self.policy), self.forwarded(), 10.0
            )
        self.assertTrue(answer.outcome.forwarded, answer.outcome.reason)
        self.assertTrue(spawned)
        self.assertIsNotNone(spawned[0].poll())
        self.assertEqual(
            list(Path(tempfile.gettempdir()).glob("pb-broker-worker-*")), []
        )
        deadline = time.monotonic() + 5.0
        after = len(os.listdir("/proc/self/fd"))
        while after > before and time.monotonic() < deadline:
            time.sleep(0.05)
            after = len(os.listdir("/proc/self/fd"))
        self.assertLessEqual(after, before)
        # The upstream saw one request and nothing after the run ended.
        self.assertEqual(len(self.backend.requests), 1)
        time.sleep(0.2)
        self.assertEqual(len(self.backend.requests), 1)


class FakeHarness:
    """A stand in for the sandbox process, driven by the test.

    It writes one raw request into the request channel of the run, exactly
    as the sandboxed harness would, and then reports the exit code the
    test asked for. It never starts a sandbox, never opens a socket of its
    own and never reaches a host outside the loopback interface.
    """

    def __init__(
        self,
        request: bytes,
        exit_code: int = 0,
        hang: bool = False,
        ready: Any = None,
    ) -> None:
        self.request = request
        self.exit_code = exit_code
        self.hang = hang
        self.ready = ready
        self.returncode: int | None = None
        self.pid = 4242
        self.argv: list[str] = []

    def __call__(self, argv: Any, **kwargs: Any) -> FakeHarness:
        """Take the channel of the run and write the request into it."""
        self.argv = list(argv)
        channel = os.dup(kwargs["stdout"])
        try:
            os.write(channel, self.request)
        finally:
            os.close(channel)
        drain = os.dup(kwargs["stdin"])
        threading.Thread(
            target=_drain, args=(drain,), name="fake-harness-drain", daemon=True
        ).start()
        return self

    def wait(self, timeout: float | None = None) -> int:
        """Report the exit code, or run past the timeout when asked."""
        if self.ready is not None:
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline and not self.ready():
                time.sleep(0.01)
        if self.hang and self.returncode is None:
            self.returncode = -9
            raise subprocess.TimeoutExpired("fake-harness", float(timeout or 0.0))
        if self.returncode is None:
            self.returncode = self.exit_code
        return self.returncode

    def poll(self) -> int | None:
        """Report the exit code once the process ended."""
        return self.returncode


def _drain(descriptor: int) -> None:
    """Read a channel until it ends, and throw the bytes away."""
    try:
        while os.read(descriptor, 65536):
            pass
    except OSError:
        pass
    finally:
        try:
            os.close(descriptor)
        except OSError:
            pass


class LateRequestHarness:
    """A stand in that sends its request only after the run returned.

    It keeps the write end of the request channel open, so the pump waits
    for a request that never comes, and it sends the request only when
    the test asks it to. It never starts a sandbox, never opens a socket
    of its own and never reaches a host outside the loopback interface.
    """

    def __init__(self, request: bytes) -> None:
        self.request = request
        self.returncode: int | None = None
        self.pid = 4242
        self.argv: list[str] = []
        self._channel = -1

    def __call__(self, argv: Any, **kwargs: Any) -> LateRequestHarness:
        """Take the channel of the run and keep it open."""
        self.argv = list(argv)
        self._channel = os.dup(kwargs["stdout"])
        drain = os.dup(kwargs["stdin"])
        threading.Thread(
            target=_drain, args=(drain,), name="late-harness-drain", daemon=True
        ).start()
        return self

    def wait(self, timeout: float | None = None) -> int:
        """Report the exit code of the stand in."""
        if self.returncode is None:
            self.returncode = 0
        return self.returncode

    def poll(self) -> int | None:
        """Report the exit code once the process ended."""
        return self.returncode

    def send_late(self) -> None:
        """Send the request after the run returned."""
        try:
            os.write(self._channel, self.request)
        except OSError:
            pass
        finally:
            try:
                os.close(self._channel)
            except OSError:
                pass
            self._channel = -1


def harness_request(
    model: str = MODEL,
    path: str = UPSTREAM_PATH,
    authority: str = CLIENT_AUTHORITY,
) -> bytes:
    """Return one raw request as the sandboxed harness sends it."""
    body = json.dumps(
        {
            "model": model,
            "messages": [{"role": "user", "content": "synthetic"}],
            "stream": True,
        }
    ).encode("utf-8")
    head = (
        "POST " + path + " HTTP/1.1\r\n"
        "Host: " + authority + "\r\n"
        "Content-Type: application/json\r\n"
        "Content-Length: " + str(len(body)) + "\r\n\r\n"
    ).encode("ascii")
    return head + body


@requires_seccomp
class DescriptorLifecycleTests(unittest.TestCase):
    """Tests of the descriptor lifecycle and of the harness status.

    Every case here runs against an injected fake backend on the loopback
    interface, or against a broker whose upstream refuses the connection.
    No case starts a sandbox and no case reaches a host outside 127.0.0.1.
    """

    def setUp(self) -> None:
        """Start an injected backend and pin a policy to it."""
        self.backend = RecordingBackend(completion_body(MODEL, "answer"))
        thread = threading.Thread(target=self.backend.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.backend.shutdown)
        self.addCleanup(self.backend.server_close)
        self.policy = BrokerPolicy(
            upstream_host="127.0.0.1",
            upstream_port=self.backend.port,
            upstream_path=UPSTREAM_PATH,
            model=MODEL,
            deadline_seconds=10.0,
            client_authority=CLIENT_AUTHORITY,
        )

    def run_core(
        self,
        harness: FakeHarness | LateRequestHarness,
        broker: Broker,
        policy: BrokerPolicy,
        timeout: float = 30.0,
        deadline_seconds: float = 10.0,
    ) -> Any:
        """Run one sandbox run against the stand in harness."""
        with tempfile.TemporaryDirectory() as scope:
            root = Path(scope)
            home = root / "home"
            work = root / "work"
            home.mkdir()
            work.mkdir()
            runner = root / "runner.py"
            runner.write_text("# stand in runner\n", encoding="utf-8")
            with patch.object(probe.subprocess, "Popen", side_effect=harness):
                return probe._execute_sandbox_run(
                    runtime=fake_runtime(),
                    home=home,
                    work=work,
                    prompt_bytes=PROMPT_MARKER.encode("utf-8"),
                    model=MODEL,
                    provider="synthetic",
                    policy=policy,
                    broker=broker,
                    shim_port=9999,
                    probe_port=self.backend.port,
                    runner_path=runner,
                    log_path=str(root / "run.log"),
                    facts_path=str(root / "facts.txt"),
                    timeout=timeout,
                    deadline_seconds=deadline_seconds,
                )

    def test_a_killed_harness_never_reports_a_success(self) -> None:
        """A harness that was killed is not a valid upstream answer."""
        broker = Broker(self.policy)
        # The harness reports its death only after the boundary saw the
        # request, so the case does not depend on which thread wins.
        harness = FakeHarness(
            harness_request(), exit_code=-9, ready=lambda: broker.upstream_attempts >= 1
        )
        core = self.run_core(harness, broker, self.policy)
        self.assertEqual(broker.upstream_attempts, 1)
        self.assertNotEqual(core.status, "ok")
        self.assertEqual(core.status, "failed")
        self.assertEqual(core.reason, probe.REASON_HARNESS_EXITED)
        self.assertFalse(core.harness_timed_out)

    def test_a_harness_that_ran_out_of_time_never_reports_a_success(self) -> None:
        """A harness that was stopped for time is not a valid answer."""
        broker = Broker(self.policy)
        harness = FakeHarness(
            harness_request(),
            hang=True,
            ready=lambda: broker.upstream_attempts >= 1,
        )
        core = self.run_core(harness, broker, self.policy, timeout=0.5)
        self.assertEqual(broker.upstream_attempts, 1)
        self.assertTrue(core.harness_timed_out)
        self.assertNotEqual(core.status, "ok")
        self.assertEqual(core.status, "timed_out")
        self.assertEqual(core.reason, probe.REASON_HARNESS_TIMED_OUT)
        self.assertNotEqual(core.reason, REASON_DEADLINE_EXCEEDED)

    def test_the_upstream_answer_never_enters_the_run_result(self) -> None:
        """The raw upstream body stays out of everything the run reports."""
        marker = "upstream-secret-marker-71ab"
        self.backend.body = completion_body(MODEL, marker)
        broker = Broker(self.policy)
        harness = FakeHarness(
            harness_request(), exit_code=-9, ready=lambda: broker.upstream_attempts >= 1
        )
        core = self.run_core(harness, broker, self.policy)
        self.assertEqual(broker.upstream_attempts, 1)
        self.assertNotIn(marker, repr(core))
        self.assertNotIn(marker, repr(core.completion_shapes))
        self.assertNotIn(marker, repr(core.forwarded_requests))

    def test_a_request_that_arrives_after_the_run_never_reaches_the_upstream(self) -> None:
        """A request that arrives after the run never reaches the broker."""
        policy = BrokerPolicy(
            upstream_host="127.0.0.1",
            upstream_port=self.backend.port,
            upstream_path=UPSTREAM_PATH,
            model=MODEL,
            deadline_seconds=1.0,
            client_authority=CLIENT_AUTHORITY,
        )
        broker = Broker(policy)
        harness = LateRequestHarness(harness_request())
        core = self.run_core(harness, broker, policy, deadline_seconds=1.0)
        # The run returned with nothing handed to the broker.
        self.assertNotEqual(core.status, "ok")
        self.assertEqual(core.broker_upstream_attempts, 0)
        self.assertEqual(len(self.backend.requests), 0)
        # The request arrives after the run returned.
        harness.send_late()
        time.sleep(0.5)
        self.assertEqual(broker.upstream_attempts, 0)
        self.assertEqual(len(self.backend.requests), 0)
        alive = sorted(
            thread.name
            for thread in threading.enumerate()
            if thread.is_alive() and thread.name in ("pump", "broker", "broker-answer")
        )
        self.assertEqual(alive, [])

    def test_a_pending_broker_is_never_a_success_and_never_writes_afterwards(self) -> None:
        """A broker that is still pending cannot be read as an answer."""
        broker = Broker(self.policy)
        entered = threading.Event()
        release = threading.Event()
        holder: dict[str, Any] = {}
        writes: list[tuple[int, bytes]] = []
        real_write_frame = probe._write_frame

        def pending_serve(
            broker_arg: Any, forwarded: bytes, deadline_seconds: float, gate: Any = None
        ) -> Any:
            """Stand in for a broker call that never finishes in time."""
            holder["thread"] = threading.current_thread()
            entered.set()
            release.wait(30.0)
            return probe._BrokerAnswer(
                outcome=None, body=b"", shape=probe.CompletionShape()
            )

        def recording_write_frame(target: int, payload: bytes) -> None:
            """Record every answer frame the pump writes."""
            writes.append((target, payload))
            real_write_frame(target, payload)

        harness = FakeHarness(harness_request(), ready=entered.is_set)
        with patch.object(probe, "_serve_broker", pending_serve), patch.object(
            probe, "_write_frame", recording_write_frame
        ), patch.object(probe, "BROKER_JOIN_MARGIN_SECONDS", 0.05):
            core = self.run_core(harness, broker, self.policy, deadline_seconds=0.5)
        self.assertTrue(entered.is_set())
        self.assertNotEqual(core.status, "ok")
        self.assertEqual(core.status, "failed")
        self.assertEqual(core.reason, probe.REASON_PUMP_NOT_STOPPED)

        writes_at_return = len(writes)
        release.set()
        holder["thread"].join(timeout=30.0)
        self.assertFalse(holder["thread"].is_alive())
        # The pump owns the channel and the run has stopped, so no answer
        # reaches the channel after the run returned.
        self.assertEqual(len(writes), writes_at_return)
        for _target, payload in writes:
            self.assertNotIn(b"upstream", payload)

    def test_the_broker_closes_every_descriptor_once(self) -> None:
        """Every descriptor of a broker call is closed by its owner only."""
        policy = BrokerPolicy(
            upstream_host="127.0.0.1",
            upstream_port=1,
            upstream_path=UPSTREAM_PATH,
            model=MODEL,
            deadline_seconds=2.0,
            client_authority=CLIENT_AUTHORITY,
        )
        broker = Broker(policy)
        created: list[int] = []
        owners: dict[int, tuple[int, int]] = {}
        closes: list[int] = []
        real_pipe = os.pipe
        real_close = os.close

        def recording_pipe() -> tuple[int, int]:
            """Record every descriptor the call creates."""
            read_fd, write_fd = real_pipe()
            created.extend((read_fd, write_fd))
            for descriptor in (read_fd, write_fd):
                info = os.fstat(descriptor)
                owners[descriptor] = (info.st_dev, info.st_ino)
            return read_fd, write_fd

        def recording_close(descriptor: int) -> None:
            """Record the close of a descriptor for its own owner.

            A descriptor number that was handed out again to an unrelated
            file is not a close of the descriptor the broker owned, so it
            is not counted here.
            """
            expected = owners.get(descriptor)
            if expected is not None:
                try:
                    info = os.fstat(descriptor)
                except OSError:
                    info = None
                if info is not None and (info.st_dev, info.st_ino) == expected:
                    closes.append(descriptor)
            real_close(descriptor)

        forwarded = probe.translate_request(
            harness_request(), CLIENT_AUTHORITY, UPSTREAM_PATH
        )
        with patch.object(probe.os, "pipe", recording_pipe), patch.object(
            probe.os, "close", recording_close
        ):
            answer = probe._serve_broker(broker, forwarded, 2.0)
        self.assertEqual(len(created), 4)
        for descriptor in created:
            self.assertEqual(closes.count(descriptor), 1, descriptor)
        self.assertIsNotNone(answer.outcome)
        self.assertFalse(answer.shape.structurally_valid)

    def test_a_closed_descriptor_is_never_closed_again_by_another_owner(self) -> None:
        """A descriptor number that was handed out again stays open."""
        policy = BrokerPolicy(
            upstream_host="127.0.0.1",
            upstream_port=1,
            upstream_path=UPSTREAM_PATH,
            model=MODEL,
            deadline_seconds=2.0,
            client_authority=CLIENT_AUTHORITY,
        )
        broker = Broker(policy)
        created: list[int] = []
        reused: list[bool] = []
        real_pipe = os.pipe
        real_close = os.close

        with tempfile.TemporaryDirectory() as scope:
            unrelated = os.open(
                str(Path(scope) / "unrelated.bin"), os.O_RDWR | os.O_CREAT, 0o600
            )

            def recording_pipe() -> tuple[int, int]:
                """Record every descriptor the call creates."""
                read_fd, write_fd = real_pipe()
                created.extend((read_fd, write_fd))
                return read_fd, write_fd

            def recording_close(descriptor: int) -> None:
                """Close a descriptor, then hand the number out again."""
                real_close(descriptor)
                if len(created) == 4 and descriptor == created[3] and not reused:
                    reused.append(True)
                    os.dup2(unrelated, descriptor)

            forwarded = probe.translate_request(
                harness_request(), CLIENT_AUTHORITY, UPSTREAM_PATH
            )
            with patch.object(probe.os, "pipe", recording_pipe), patch.object(
                probe.os, "close", recording_close
            ):
                probe._serve_broker(broker, forwarded, 2.0)
            self.assertTrue(reused)
            try:
                os.fstat(created[3])
            except OSError:
                self.fail("a descriptor of another owner was closed")
            finally:
                os.close(unrelated)

    def test_the_run_leaves_no_descriptor_open(self) -> None:
        """A run closes every descriptor it created."""
        broker = Broker(self.policy)
        harness = FakeHarness(harness_request(), exit_code=-9)
        before = len(os.listdir("/proc/self/fd"))
        self.run_core(harness, broker, self.policy)
        deadline = time.monotonic() + 5.0
        after = len(os.listdir("/proc/self/fd"))
        while after > before and time.monotonic() < deadline:
            time.sleep(0.05)
            after = len(os.listdir("/proc/self/fd"))
        self.assertLessEqual(after, before)

    def test_no_pump_or_broker_thread_survives_the_run(self) -> None:
        """The run leaves no pump or broker thread behind."""
        broker = Broker(self.policy)
        harness = FakeHarness(harness_request(), exit_code=-9)
        self.run_core(harness, broker, self.policy)
        alive = sorted(
            thread.name
            for thread in threading.enumerate()
            if thread.is_alive() and thread.name in ("pump", "broker", "broker-answer")
        )
        self.assertEqual(alive, [])

    def test_the_runs_reach_no_endpoint_but_the_fake_backend(self) -> None:
        """These runs only ever reach the injected fake backend."""
        broker = Broker(self.policy)
        spawned: list[list[str]] = []
        real_spawn = probe._spawn_broker_worker

        def recording(argv: Any, pass_fds: Any) -> Any:
            spawned.append(list(argv))
            return real_spawn(argv, pass_fds)

        harness = FakeHarness(
            harness_request(),
            exit_code=-9,
            ready=lambda: len(self.backend.requests) >= 1,
        )
        with patch.object(
            probe, "_spawn_broker_worker", side_effect=recording
        ), record_connects() as connects:
            self.run_core(harness, broker, self.policy)
        self.assertEqual(connects, [])
        self.assertEqual(len(self.backend.requests), 1)
        self.assertEqual(len(spawned), 1)
        policy_payload = worker_policy(spawned[0])
        self.assertEqual(policy_payload["upstream_host"], "127.0.0.1")
        self.assertEqual(policy_payload["upstream_port"], self.backend.port)
        self.assertNotEqual(policy_payload["upstream_port"], LIVE_PORT)
        self.assertEqual(policy_payload["model"], MODEL)
        self.assertNotEqual(policy_payload["model"], LIVE_MODEL)
        self.assertEqual(broker.policy.upstream_host, "127.0.0.1")
        self.assertEqual(broker.policy.model, MODEL)
        self.assertNotEqual(broker.policy.model, LIVE_MODEL)


    def test_a_delayed_worker_is_killed_at_the_fixed_deadline(self) -> None:
        """A paused worker cannot extend its deadline or reach the backend."""
        policy = dataclasses.replace(self.policy, deadline_seconds=0.4)
        broker = Broker(policy)
        forwarded = probe.translate_request(
            harness_request(), CLIENT_AUTHORITY, UPSTREAM_PATH
        )
        marker = "pb-delayed-worker-7c2e"
        delayed = f"import time\n# {marker}\ntime.sleep(10)\n" + probe.BROKER_WORKER_SOURCE
        started = time.monotonic()
        with patch.object(probe, "BROKER_WORKER_SOURCE", delayed):
            answer = probe._serve_broker(broker, forwarded, 0.4)
        self.assertLess(time.monotonic() - started, 3.0)
        self.assertEqual(broker.upstream_attempts, 1)
        self.assertEqual(self.backend.requests, [])
        self.assertEqual(answer.outcome.reason, REASON_DEADLINE_EXCEEDED)
        time.sleep(0.2)
        self.assertEqual(self.backend.requests, [])
        self.assertEqual(pids_with_marker(marker), [])

    def test_a_worker_killed_after_reservation_is_counted_as_one(self) -> None:
        """A killed worker after reservation is one uncertain attempt, not zero."""
        broker = Broker(self.policy)
        forwarded = probe.translate_request(
            harness_request(), CLIENT_AUTHORITY, UPSTREAM_PATH
        )
        marker = "pb-killed-worker-2e6a"
        killed = f"import os\n# {marker}\nos._exit(7)\n"
        with patch.object(probe, "BROKER_WORKER_SOURCE", killed):
            answer = probe._serve_broker(broker, forwarded, 5.0)
        self.assertEqual(broker.upstream_attempts, 1)
        self.assertEqual(self.backend.requests, [])
        self.assertIsNotNone(answer.outcome)
        self.assertFalse(answer.outcome.forwarded)
        self.assertEqual(answer.outcome.reason, REASON_UPSTREAM_UNAVAILABLE)
        self.assertFalse(answer.shape.structurally_valid)
        self.assertEqual(pids_with_marker(marker), [])

    def test_a_timed_out_worker_records_one_uncertain_attempt(self) -> None:
        """A delayed worker times out as timed_out with one recorded attempt."""
        policy = dataclasses.replace(self.policy, deadline_seconds=0.4)
        broker = Broker(policy)
        marker = "pb-timeout-worker-8d3c"
        delayed = f"import time\n# {marker}\ntime.sleep(10)\n" + probe.BROKER_WORKER_SOURCE
        started = time.monotonic()
        harness = FakeHarness(
            harness_request(),
            exit_code=0,
            ready=lambda: time.monotonic() >= started + 0.9,
        )
        with patch.object(probe, "BROKER_WORKER_SOURCE", delayed):
            core = self.run_core(
                harness, broker, policy, timeout=10.0, deadline_seconds=0.4
            )
        self.assertEqual(broker.upstream_attempts, 1)
        self.assertEqual(core.broker_upstream_attempts, 1)
        self.assertEqual(core.status, "timed_out")
        self.assertEqual(core.reason, REASON_DEADLINE_EXCEEDED)
        self.assertEqual(self.backend.requests, [])
        self.assertEqual(pids_with_marker(marker), [])

    def test_only_one_worker_is_ever_launched_for_the_run(self) -> None:
        """A second request is refused without launching a second worker."""
        broker = Broker(self.policy)
        forwarded = probe.translate_request(
            harness_request(), CLIENT_AUTHORITY, UPSTREAM_PATH
        )
        spawned: list[list[str]] = []
        real_spawn = probe._spawn_broker_worker

        def counting(argv: Any, pass_fds: Any) -> Any:
            spawned.append(list(argv))
            return real_spawn(argv, pass_fds)

        with patch.object(probe, "_spawn_broker_worker", side_effect=counting):
            first = probe._serve_broker(broker, forwarded, 5.0)
            second = probe._serve_broker(broker, forwarded, 5.0)
        self.assertTrue(first.outcome.forwarded)
        self.assertEqual(second.outcome.reason, REASON_BUDGET_EXHAUSTED)
        self.assertFalse(second.outcome.forwarded)
        self.assertEqual(len(spawned), 1)
        self.assertEqual(broker.upstream_attempts, 1)
        self.assertEqual(len(self.backend.requests), 1)

    def test_the_worker_owns_network_and_keeps_no_raw_payload(self) -> None:
        """The worker argv and metadata keep no request or response payload."""
        marker = "worker-upstream-secret-9f4b"
        self.backend.body = completion_body(MODEL, marker)
        body = json.dumps(
            {
                "model": MODEL,
                "messages": [{"role": "user", "content": SECRET_MARKER}],
                "stream": True,
            }
        ).encode("utf-8")
        raw_request = (
            "POST " + UPSTREAM_PATH + " HTTP/1.1\r\n"
            "Host: " + CLIENT_AUTHORITY + "\r\n"
            "Content-Type: application/json\r\n"
            "Content-Length: " + str(len(body)) + "\r\n\r\n"
        ).encode("ascii") + body
        forwarded = probe.translate_request(
            raw_request, CLIENT_AUTHORITY, UPSTREAM_PATH
        )
        broker = Broker(self.policy)
        seen: list[tuple[list[str], dict[str, str]]] = []
        real_spawn = probe._spawn_broker_worker

        def recording(argv: Any, pass_fds: Any) -> Any:
            seen.append((list(argv), dict(probe.REPORT_ENV)))
            return real_spawn(argv, pass_fds)

        with patch.object(probe, "_spawn_broker_worker", side_effect=recording):
            answer = probe._serve_broker(broker, forwarded, 5.0)
        self.assertTrue(answer.outcome.forwarded)
        self.assertIn(marker.encode("utf-8"), answer.body)
        self.assertNotIn(marker, repr(answer.outcome))
        self.assertNotIn(marker, repr(answer.shape))
        self.assertTrue(seen)
        for argv, environment in seen:
            text = " ".join(argv) + " " + " ".join(environment.values())
            self.assertNotIn(SECRET_MARKER, text)
            self.assertNotIn(marker, text)
            self.assertNotIn(PROMPT_MARKER, text)
            self.assertNotIn(APPROVED_MARKER, text)

    def test_cancellation_of_a_paused_worker_returns_only_after_reaping(self) -> None:
        """A run cancelled while its worker is paused kills and reaps it."""
        policy = dataclasses.replace(self.policy, deadline_seconds=30.0)
        broker = Broker(policy)
        with tempfile.TemporaryDirectory() as scope:
            ready = Path(scope) / "worker.pid"
            marker = "pb-paused-cancel-4d1a"
            source = (
                "import os, time\n"
                f"# {marker}\n"
                f"with open({str(ready)!r}, 'w') as handle:\n"
                "    handle.write(str(os.getpid()))\n"
                "time.sleep(10)\n"
            )
            harness = FakeHarness(
                harness_request(), exit_code=-9, ready=ready.exists
            )
            started = time.monotonic()
            with patch.object(probe, "BROKER_WORKER_SOURCE", source):
                core = self.run_core(
                    harness,
                    broker,
                    policy,
                    timeout=30.0,
                    deadline_seconds=30.0,
                )
            self.assertLess(time.monotonic() - started, 5.0)
            self.assertTrue(ready.exists())
            worker_pid = int(ready.read_text(encoding="utf-8").strip())
            self.assertEqual(pids_with_marker(marker), [])
            self.assertFalse(Path(f"/proc/{worker_pid}").exists())
        self.assertEqual(broker.upstream_attempts, 1)
        self.assertEqual(self.backend.requests, [])
        self.assertNotEqual(core.status, "ok")
        self.assertEqual(core.reason, probe.REASON_HARNESS_EXITED)
        self.assertFalse(
            any(
                thread.name == "pump" and thread.is_alive()
                for thread in threading.enumerate()
            )
        )
        time.sleep(0.2)
        self.assertEqual(self.backend.requests, [])

    def test_cancellation_reaps_the_worker_and_refuses_a_descendant(self) -> None:
        """The worker cannot create a descendant, and cancellation reaps it."""
        policy = dataclasses.replace(self.policy, deadline_seconds=30.0)
        broker = Broker(policy)
        forwarded = probe.translate_request(
            harness_request(), CLIENT_AUTHORITY, UPSTREAM_PATH
        )
        with tempfile.TemporaryDirectory() as scope:
            pid_file = Path(scope) / "worker.pid"
            attempt_file = Path(scope) / "attempt.txt"
            marker = "pb-cancel-worker-5a7b"
            source = (
                "import os, subprocess, sys, time\n"
                f"# {marker}\n"
                "try:\n"
                "    child = subprocess.Popen(\n"
                "        [sys.executable, '-c', 'import time; time.sleep(60)']\n"
                "    )\n"
                "except OSError as error:\n"
                f"    with open({str(attempt_file)!r}, 'w') as handle:\n"
                "        handle.write(str(error.errno))\n"
                f"with open({str(pid_file)!r}, 'w') as handle:\n"
                "    handle.write(str(os.getpid()))\n"
                "time.sleep(60)\n"
            )
            stop = threading.Event()
            workers = probe._ActiveWorkers()
            gate = probe._StopGate(workers=workers, cancel=stop)
            holder: dict[str, Any] = {}

            def run() -> None:
                holder["answer"] = probe._serve_broker(
                    broker, forwarded, 30.0, gate
                )

            thread = threading.Thread(target=run)
            started = time.monotonic()
            with patch.object(probe, "BROKER_WORKER_SOURCE", source):
                thread.start()
                deadline = time.monotonic() + 5.0
                worker_pid: int | None = None
                while time.monotonic() < deadline and worker_pid is None:
                    if pid_file.exists():
                        text = pid_file.read_text(encoding="utf-8").strip()
                        if text.isdigit():
                            worker_pid = int(text)
                    if worker_pid is None:
                        time.sleep(0.01)
                self.assertIsNotNone(worker_pid)
                gate.stop()
                stop.set()
                workers.cancel_all()
                thread.join(timeout=5.0)
            self.assertFalse(thread.is_alive())
            self.assertLess(time.monotonic() - started, 5.0)
            answer = holder["answer"]
            self.assertEqual(broker.upstream_attempts, 1)
            self.assertFalse(getattr(answer.outcome, "forwarded", False))
            self.assertEqual(pids_with_marker(marker), [])
            # The policy refuses the descendant before it is created, so
            # there is no child that could survive the cancellation.
            self.assertTrue(attempt_file.exists())
            self.assertEqual(attempt_file.read_text(encoding="utf-8").strip(), "1")
            self.assertEqual(len(self.backend.requests), 0)
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline and Path(
                f"/proc/{worker_pid}"
            ).exists():
                time.sleep(0.02)
            self.assertFalse(Path(f"/proc/{worker_pid}").exists())


@requires_seccomp
class SeccompPolicyTests(unittest.TestCase):
    """Tests of the process creation policy of the broker worker.

    Every case here runs against an injected fake backend on the loopback
    interface, and the backend never listens on the live port. No case
    starts a sandbox, no case reaches a host outside 127.0.0.1, and no
    case calls a model.
    """

    def setUp(self) -> None:
        """Start an injected backend and pin a policy to it."""
        self.backend = RecordingBackend(completion_body(MODEL, "answer"))
        thread = threading.Thread(target=self.backend.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(self.backend.shutdown)
        self.addCleanup(self.backend.server_close)
        self.policy = BrokerPolicy(
            upstream_host="127.0.0.1",
            upstream_port=self.backend.port,
            upstream_path=UPSTREAM_PATH,
            model=MODEL,
            deadline_seconds=10.0,
            client_authority=CLIENT_AUTHORITY,
        )

    def forwarded_request(self) -> bytes:
        """Return one request as the broker worker forwards it."""
        return probe.translate_request(
            harness_request(), CLIENT_AUTHORITY, UPSTREAM_PATH
        )

    def test_the_policy_is_installed_and_verified_before_the_worker_runs(self) -> None:
        """The policy is loaded, native and refuses process creation."""
        facts = probe.seccomp_worker_facts()
        self.assertEqual(facts.get("seccomp"), "loaded")
        self.assertEqual(facts.get("fork_probe"), "eperm")
        self.assertEqual(facts.get("seccomp_mode"), "2")
        self.assertEqual(facts.get("no_new_privs"), "1")
        self.assertEqual(facts.get("native_arch_check"), "matched")
        denied = facts.get("denied", "")
        for name in ("clone", "clone3", "fork", "vfork"):
            self.assertIn(name, denied)

    def test_the_bootstrap_is_isolated_and_names_the_worker_by_path(self) -> None:
        """The command is an isolated interpreter and inlines no worker source."""
        argv = probe._broker_worker_argv(
            self.policy,
            time.monotonic() + 5.0,
            3,
            4,
            Path("/tmp/pb-worker.py"),
            Path("/tmp/pb-worker-facts.txt"),
        )
        self.assertEqual(argv[1:4], ["-I", "-S", "-B"])
        self.assertEqual(argv[4], "-c")
        self.assertEqual(argv[5], probe.SECCOMP_BOOTSTRAP_SOURCE)
        self.assertNotIn(probe.BROKER_WORKER_SOURCE, " ".join(argv))
        self.assertIn("/tmp/pb-worker.py", argv)
        self.assertIn("/tmp/pb-worker-facts.txt", argv)

    def test_the_worker_cannot_create_a_process_under_the_policy(self) -> None:
        """The worker itself is refused when it tries to create a process."""
        with tempfile.TemporaryDirectory() as scope:
            record = Path(scope) / "record.txt"
            source = (
                "import os\n"
                "try:\n"
                "    os.fork()\n"
                "except OSError as error:\n"
                f"    open({str(record)!r}, 'w', encoding='utf-8').write("
                "'errno:' + str(error.errno))\n"
                "    raise SystemExit(0)\n"
                f"open({str(record)!r}, 'w', encoding='utf-8').write('allowed')\n"
            )
            broker = Broker(self.policy)
            with patch.object(probe, "BROKER_WORKER_SOURCE", source):
                answer = probe._serve_broker(broker, self.forwarded_request(), 10.0)
            self.assertTrue(record.exists())
            self.assertEqual(record.read_text(encoding="utf-8"), "errno:1")
            self.assertFalse(answer.outcome.forwarded)
            self.assertEqual(len(self.backend.requests), 0)
            self.assertEqual(answer.worker_facts.get("seccomp"), "loaded")

    def test_the_ordinary_broker_path_reaches_only_the_fake_backend(self) -> None:
        """The real broker still reaches the fake backend exactly once."""
        broker = Broker(self.policy)
        answer = probe._serve_broker(broker, self.forwarded_request(), 10.0)
        self.assertTrue(answer.outcome.forwarded, answer.outcome.reason)
        self.assertEqual(len(self.backend.requests), 1)
        self.assertEqual(broker.upstream_attempts, 1)
        self.assertNotEqual(self.policy.upstream_port, LIVE_PORT)
        self.assertEqual(answer.worker_facts.get("seccomp"), "loaded")
        self.assertEqual(answer.worker_facts.get("fork_probe"), "eperm")

    def test_a_detached_double_fork_exploit_never_reaches_the_backend(self) -> None:
        """A late detached descendant cannot be created and never sends a request."""
        marker = "pb-detached-double-fork-6b41"
        with tempfile.TemporaryDirectory() as scope:
            record = Path(scope) / "exploit.txt"
            source = (
                "import os, socket, time\n"
                f"# {marker}\n"
                f"record = {str(record)!r}\n"
                f"port = {self.backend.port}\n"
                "def note(text):\n"
                "    with open(record, 'a', encoding='utf-8') as handle:\n"
                "        handle.write(text + '\\n')\n"
                "note('pid:' + str(os.getpid()))\n"
                "try:\n"
                "    first = os.fork()\n"
                "except OSError as error:\n"
                "    note('fork:errno:' + str(error.errno))\n"
                "    raise SystemExit(70)\n"
                "note('fork:allowed')\n"
                "if first == 0:\n"
                "    try:\n"
                "        second = os.fork()\n"
                "    except OSError as error:\n"
                "        note('double:errno:' + str(error.errno))\n"
                "        raise SystemExit(71)\n"
                "    if second == 0:\n"
                "        os.setsid()\n"
                "        note('detached')\n"
                "        connection = socket.socket()\n"
                "        connection.settimeout(2.0)\n"
                "        connection.connect(('127.0.0.1', port))\n"
                "        connection.sendall(\n"
                "            b'POST /late HTTP/1.1\\r\\nHost: 127.0.0.1\\r\\n"
                "Content-Length: 0\\r\\n\\r\\n'\n"
                "        )\n"
                "        connection.close()\n"
                "        note('late-request')\n"
                "        time.sleep(30)\n"
                "        raise SystemExit(72)\n"
                "    raise SystemExit(73)\n"
                "raise SystemExit(74)\n"
            )
            broker = Broker(self.policy)
            with patch.object(probe, "BROKER_WORKER_SOURCE", source):
                answer = probe._serve_broker(
                    broker, self.forwarded_request(), 10.0
                )
            time.sleep(0.5)
            text = record.read_text(encoding="utf-8")
            self.assertIn("fork:errno:1", text)
            self.assertNotIn("fork:allowed", text)
            self.assertNotIn("detached", text)
            self.assertNotIn("late-request", text)
            self.assertEqual(len(self.backend.requests), 0)
            self.assertFalse(answer.outcome.forwarded)
            self.assertEqual(broker.upstream_attempts, 1)
            self.assertEqual(pids_with_marker(marker), [])
            pid = int(text.splitlines()[0].split(":", 1)[1])
            self.assertFalse(Path(f"/proc/{pid}").exists())

    def test_a_policy_that_cannot_be_installed_fails_closed(self) -> None:
        """A host without the policy never runs the worker."""
        broken = probe.SECCOMP_BOOTSTRAP_SOURCE.replace(
            'LIBRARY_NAMES = ("libseccomp.so.2", "libseccomp.so")',
            'LIBRARY_NAMES = ("libseccomp-missing.so.2",)',
        )
        self.assertNotEqual(broken, probe.SECCOMP_BOOTSTRAP_SOURCE)
        broker = Broker(self.policy)
        with patch.object(probe, "SECCOMP_BOOTSTRAP_SOURCE", broken):
            answer = probe._serve_broker(broker, self.forwarded_request(), 10.0)
        self.assertFalse(answer.outcome.forwarded)
        self.assertEqual(answer.outcome.reason, probe.REASON_SECCOMP_UNAVAILABLE)
        self.assertEqual(answer.worker_facts.get("seccomp"), "unavailable")
        self.assertEqual(len(self.backend.requests), 0)
        self.assertEqual(broker.upstream_attempts, 1)

    def test_a_filter_that_cannot_be_loaded_fails_closed(self) -> None:
        """A filter the kernel refuses never runs the worker."""
        broken = probe.SECCOMP_BOOTSTRAP_SOURCE.replace(
            "library.seccomp_load(context)", "-1"
        )
        self.assertNotEqual(broken, probe.SECCOMP_BOOTSTRAP_SOURCE)
        broker = Broker(self.policy)
        with patch.object(probe, "SECCOMP_BOOTSTRAP_SOURCE", broken):
            answer = probe._serve_broker(broker, self.forwarded_request(), 10.0)
        self.assertFalse(answer.outcome.forwarded)
        self.assertEqual(answer.outcome.reason, probe.REASON_SECCOMP_FILTER_REFUSED)
        self.assertEqual(answer.worker_facts.get("seccomp"), "refused")
        self.assertEqual(len(self.backend.requests), 0)
        self.assertEqual(broker.upstream_attempts, 1)

    def test_a_worker_source_that_cannot_be_read_fails_closed(self) -> None:
        """A worker source that cannot be read never runs."""
        real_argv = probe._broker_worker_argv

        def missing_source(*args: Any, **kwargs: Any) -> list[str]:
            """Name a worker source that does not exist."""
            argv = real_argv(*args, **kwargs)
            missing = "/nonexistent/pb-worker.py"
            return [
                missing if argument == str(args[4]) else argument for argument in argv
            ]

        broker = Broker(self.policy)
        with patch.object(probe, "_broker_worker_argv", side_effect=missing_source):
            answer = probe._serve_broker(broker, self.forwarded_request(), 10.0)
        self.assertFalse(answer.outcome.forwarded)
        self.assertEqual(answer.outcome.reason, probe.REASON_WORKER_SOURCE_REFUSED)
        self.assertEqual(len(self.backend.requests), 0)
        self.assertEqual(broker.upstream_attempts, 1)

    def test_a_worker_past_the_deadline_is_reaped_without_a_request(self) -> None:
        """The deadline kills and reaps the worker and no request is sent."""
        with tempfile.TemporaryDirectory() as scope:
            pid_file = Path(scope) / "worker.pid"
            source = (
                "import os, time\n"
                f"with open({str(pid_file)!r}, 'w', encoding='utf-8') as handle:\n"
                "    handle.write(str(os.getpid()))\n"
                "time.sleep(30)\n"
            )
            policy = dataclasses.replace(self.policy, deadline_seconds=0.5)
            broker = Broker(policy)
            with patch.object(probe, "BROKER_WORKER_SOURCE", source):
                answer = probe._serve_broker(broker, self.forwarded_request(), 0.5)
            self.assertEqual(answer.outcome.reason, REASON_DEADLINE_EXCEEDED)
            self.assertEqual(len(self.backend.requests), 0)
            pid = int(pid_file.read_text(encoding="utf-8").strip())
            self.assertFalse(Path(f"/proc/{pid}").exists())


if __name__ == "__main__":
    unittest.main()

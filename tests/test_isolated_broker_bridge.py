"""Offline tests for the synthetic-only PB-006 isolated broker bridge.

Every case runs against a fake client inside a bubblewrap network namespace
and a fake loopback backend inside the test process. No test contacts a
model, a provider, a profile, the ``bee`` host, or any host outside
127.0.0.1, and nothing here claims that the broker transport, the sandbox, or
the approved snapshot is production safe.

The ``bee`` authority used here is a label on the fake loopback backend. The
broker connects to a pinned numeric address and sends a fixed ``Host`` value,
so the tests show that an approved name can be used without resolving it and
without letting the caller choose the upstream origin.
"""

from __future__ import annotations

import hashlib
import io
import ipaddress
import json
import os
import shutil
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from typing import Any
from unittest.mock import patch

import isolated_broker_bridge as bridge

from projectbrain.inference_broker import (
    REASON_HOST_NOT_ALLOWED,
    REASON_MODEL_NOT_ALLOWED,
    REASON_PATH_NOT_ALLOWED,
    BrokerPolicy,
)

requires_bwrap = unittest.skipUnless(
    shutil.which("bwrap"), "bubblewrap is not installed; isolation is unavailable"
)

MODEL = "synthetic-local-model"
PATH = "/v1/chat/completions"
MARKER = "synthetic-payload-marker-4f2b"
BEE = "bee"
SANDBOX_ENV = {"HOME", "LANG", "PATH", "PWD"}


def _pids_with(token: str) -> list[str]:
    """Return the pids whose command line mentions the token."""
    found: list[str] = []
    needle = token.encode("utf-8")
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


def _open_descriptors() -> set[str]:
    """Return the descriptors this process currently holds open."""
    try:
        return set(os.listdir("/proc/self/fd"))
    except OSError:
        return set()


class IsolatedBrokerBridgeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.descriptors = _open_descriptors()

    def assertNoLeftovers(self, token: str) -> None:
        """Assert that the sandbox left no process and no descriptor behind."""
        self.assertEqual(_pids_with(token), [])
        self.assertEqual(_open_descriptors() - self.descriptors, set())

    @requires_bwrap
    def test_correct_request_is_forwarded_once(self) -> None:
        outcome = bridge.run_bridge(bridge.BridgeConfig(model=MODEL, marker=MARKER))
        self.addCleanup(self.assertNoLeftovers, outcome.run_token)
        self.assertEqual(outcome.status, "ok", outcome.reason)
        self.assertTrue(outcome.forwarded)
        self.assertEqual(outcome.http_status, 200)
        self.assertEqual(outcome.broker_reason, "ok")
        self.assertFalse(outcome.extra_request)
        self.assertEqual(outcome.upstream_attempts, 1)
        self.assertEqual(len(outcome.upstream), 1)
        forwarded = outcome.upstream[0]
        self.assertEqual(forwarded.method, "POST")
        self.assertEqual(forwarded.path, PATH)
        self.assertEqual(forwarded.model, MODEL)
        self.assertTrue(forwarded.host.startswith("127.0.0.1:"))
        expected = bridge.expected_request_body(MODEL, MARKER)
        self.assertEqual(forwarded.body_sha256, hashlib.sha256(expected).hexdigest())
        self.assertEqual(forwarded.content_length, len(expected))
        self.assertEqual(outcome.client_report["http_status"], 200)

    @requires_bwrap
    def test_sandbox_cannot_reach_the_host_network(self) -> None:
        outcome = bridge.run_bridge(bridge.BridgeConfig(model=MODEL, marker=MARKER))
        self.addCleanup(self.assertNoLeftovers, outcome.run_token)
        report = outcome.client_report
        self.assertEqual(report["host_loopback"], "blocked")
        self.assertEqual(report["external_network"], "blocked")
        self.assertEqual(len(outcome.upstream), 1)

    @requires_bwrap
    def test_sandbox_inherits_no_host_environment(self) -> None:
        os.environ["PB_HOST_ENV_MARKER"] = "host-value"
        self.addCleanup(os.environ.pop, "PB_HOST_ENV_MARKER", None)
        outcome = bridge.run_bridge(bridge.BridgeConfig(model=MODEL, marker=MARKER))
        self.addCleanup(self.assertNoLeftovers, outcome.run_token)
        names = outcome.client_report["env_names"]
        self.assertNotIn("PB_HOST_ENV_MARKER", names)
        self.assertTrue(set(names) <= SANDBOX_ENV, names)

    @requires_bwrap
    def test_wrong_route_is_refused_without_contacting_the_upstream(self) -> None:
        outcome = bridge.run_bridge(
            bridge.BridgeConfig(model=MODEL, request_path="/v1/embeddings")
        )
        self.addCleanup(self.assertNoLeftovers, outcome.run_token)
        self.assertEqual(outcome.status, "refused", outcome.reason)
        self.assertEqual(outcome.reason, REASON_PATH_NOT_ALLOWED)
        self.assertEqual(outcome.http_status, 404)
        self.assertFalse(outcome.forwarded)
        self.assertEqual(outcome.upstream_attempts, 0)
        self.assertEqual(outcome.upstream, ())

    @requires_bwrap
    def test_wrong_model_is_refused_without_contacting_the_upstream(self) -> None:
        outcome = bridge.run_bridge(
            bridge.BridgeConfig(model=MODEL, request_model="other-model")
        )
        self.addCleanup(self.assertNoLeftovers, outcome.run_token)
        self.assertEqual(outcome.status, "refused", outcome.reason)
        self.assertEqual(outcome.reason, REASON_MODEL_NOT_ALLOWED)
        self.assertEqual(outcome.http_status, 400)
        self.assertFalse(outcome.forwarded)
        self.assertEqual(outcome.upstream_attempts, 0)
        self.assertEqual(outcome.upstream, ())

    @requires_bwrap
    def test_wrong_host_is_refused_without_contacting_the_upstream(self) -> None:
        outcome = bridge.run_bridge(
            bridge.BridgeConfig(model=MODEL, request_host="evil.example:9292")
        )
        self.addCleanup(self.assertNoLeftovers, outcome.run_token)
        self.assertEqual(outcome.status, "refused", outcome.reason)
        self.assertEqual(outcome.reason, REASON_HOST_NOT_ALLOWED)
        self.assertEqual(outcome.http_status, 400)
        self.assertFalse(outcome.forwarded)
        self.assertEqual(outcome.upstream_attempts, 0)
        self.assertEqual(outcome.upstream, ())

    @requires_bwrap
    def test_unauthorized_client_host_is_refused(self) -> None:
        """A client authority that the policy does not allow is refused."""
        cases = {
            "named": bridge.BridgeConfig(request_host="evil.example:9292"),
            "other_named": bridge.BridgeConfig(
                client_authority=BEE, request_host="bee.other:9292"
            ),
        }
        for name, config in cases.items():
            with self.subTest(case=name):
                outcome = bridge.run_bridge(config)
                self.addCleanup(self.assertNoLeftovers, outcome.run_token)
                self.assertEqual(outcome.status, "refused", outcome.reason)
                self.assertEqual(outcome.reason, REASON_HOST_NOT_ALLOWED)
                self.assertEqual(outcome.http_status, 400)
                self.assertFalse(outcome.forwarded)
                self.assertEqual(outcome.upstream_attempts, 0)
                self.assertEqual(outcome.upstream, ())

    @requires_bwrap
    def test_approved_name_reaches_the_pinned_numeric_backend(self) -> None:
        """An approved name reaches the backend over a pinned numeric address.

        The ``bee`` authority is a label on the fake loopback backend. The
        broker connects to the pinned numeric loopback address, sends the
        fixed ``bee`` ``Host`` value upstream, and never resolves a name to
        reach the backend.
        """
        outcome = bridge.run_bridge(
            bridge.BridgeConfig(
                model=MODEL,
                marker=MARKER,
                client_authority=BEE,
                upstream_host_header=BEE,
            )
        )
        self.addCleanup(self.assertNoLeftovers, outcome.run_token)
        self.assertEqual(outcome.status, "ok", outcome.reason)
        self.assertTrue(outcome.forwarded)
        self.assertEqual(outcome.upstream_attempts, 1)
        self.assertEqual(len(outcome.upstream), 1)
        forwarded = outcome.upstream[0]
        self.assertEqual(forwarded.host, BEE)
        self.assertEqual(forwarded.path, PATH)
        self.assertEqual(forwarded.model, MODEL)
        self.assertTrue(forwarded.peer.startswith("127.0.0.1:"))
        expected = bridge.expected_request_body(MODEL, MARKER)
        self.assertEqual(forwarded.body_sha256, hashlib.sha256(expected).hexdigest())
        for host in outcome.resolved_hosts:
            self.assertTrue(ipaddress.ip_address(host), host)
        self.assertNotIn(BEE, outcome.resolved_hosts)
        self.assertEqual(outcome.client_report["host_loopback"], "blocked")
        self.assertEqual(outcome.client_report["external_network"], "blocked")

    @requires_bwrap
    def test_upstream_host_is_never_derived_from_the_request(self) -> None:
        """The upstream ``Host`` is the pinned value, not the caller's."""
        outcome = bridge.run_bridge(
            bridge.BridgeConfig(
                model=MODEL,
                client_authority=BEE,
                upstream_host_header="bee.upstream",
            )
        )
        self.addCleanup(self.assertNoLeftovers, outcome.run_token)
        self.assertEqual(outcome.status, "ok", outcome.reason)
        self.assertEqual(len(outcome.upstream), 1)
        forwarded = outcome.upstream[0]
        self.assertEqual(forwarded.host, "bee.upstream")
        self.assertNotEqual(forwarded.host, BEE)
        self.assertNotIn("127.0.0.1", forwarded.host)
        self.assertTrue(forwarded.peer.startswith("127.0.0.1:"))
        for host in outcome.resolved_hosts:
            self.assertTrue(ipaddress.ip_address(host), host)

    @requires_bwrap
    def test_numeric_defaults_are_unchanged(self) -> None:
        """Without the separate pins the broker keeps its numeric defaults."""
        outcome = bridge.run_bridge(bridge.BridgeConfig(model=MODEL))
        self.addCleanup(self.assertNoLeftovers, outcome.run_token)
        self.assertEqual(outcome.status, "ok", outcome.reason)
        self.assertEqual(len(outcome.upstream), 1)
        forwarded = outcome.upstream[0]
        self.assertTrue(forwarded.host.startswith("127.0.0.1:"))
        self.assertNotIn(BEE, forwarded.host)
        policy = BrokerPolicy(
            upstream_host="127.0.0.1",
            upstream_port=9292,
            upstream_path=PATH,
            model=MODEL,
        )
        self.assertEqual(policy.client_authority, policy.authority)
        self.assertEqual(policy.upstream_host_header, policy.authority)

    @requires_bwrap
    def test_a_second_request_is_refused(self) -> None:
        outcome = bridge.run_bridge(
            bridge.BridgeConfig(model=MODEL, mode="double", marker=MARKER)
        )
        self.addCleanup(self.assertNoLeftovers, outcome.run_token)
        self.assertEqual(outcome.status, "rejected", outcome.reason)
        self.assertTrue(outcome.extra_request)
        self.assertLessEqual(len(outcome.upstream), 1)
        self.assertLessEqual(outcome.upstream_attempts, 1)

    @requires_bwrap
    def test_no_payload_is_logged(self) -> None:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            outcome = bridge.run_bridge(
                bridge.BridgeConfig(model=MODEL, marker=MARKER)
            )
        self.addCleanup(self.assertNoLeftovers, outcome.run_token)
        self.assertEqual(outcome.status, "ok", outcome.reason)
        self.assertNotIn(MARKER, stdout.getvalue())
        self.assertNotIn(MARKER, stderr.getvalue())
        self.assertNotIn(MARKER, repr(outcome))
        self.assertNotIn(MARKER, json.dumps(outcome.client_report, default=str))

    @requires_bwrap
    def test_timeout_fails_closed(self) -> None:
        outcome = bridge.run_bridge(
            bridge.BridgeConfig(model=MODEL, mode="stall", timeout=2.0)
        )
        self.addCleanup(self.assertNoLeftovers, outcome.run_token)
        self.assertEqual(outcome.status, "timed_out", outcome.reason)
        self.assertFalse(outcome.forwarded)
        self.assertEqual(outcome.upstream, ())
        self.assertEqual(outcome.upstream_attempts, 0)

    @requires_bwrap
    def test_cancellation_fails_closed(self) -> None:
        cancel = threading.Event()
        holder: dict[str, bridge.BridgeOutcome] = {}
        thread = threading.Thread(
            target=lambda: holder.setdefault(
                "outcome",
                bridge.run_bridge(
                    bridge.BridgeConfig(model=MODEL, mode="stall", timeout=20.0),
                    cancel=cancel,
                ),
            )
        )
        started = time.monotonic()
        thread.start()
        time.sleep(1.0)
        cancel.set()
        thread.join(timeout=10.0)
        self.assertFalse(thread.is_alive(), "the bridge did not stop at cancellation")
        outcome = holder["outcome"]
        self.addCleanup(self.assertNoLeftovers, outcome.run_token)
        self.assertEqual(outcome.status, "cancelled", outcome.reason)
        self.assertFalse(outcome.forwarded)
        self.assertEqual(outcome.upstream, ())
        self.assertLess(time.monotonic() - started, 10.0)

    def test_unavailable_bubblewrap_fails_closed(self) -> None:
        with patch("isolated_broker_bridge.shutil.which", return_value=None):
            outcome = bridge.run_bridge(bridge.BridgeConfig(model=MODEL))
        self.assertEqual(outcome.status, "unavailable")
        self.assertIn("bubblewrap", outcome.reason)
        self.assertFalse(outcome.forwarded)
        self.assertEqual(outcome.upstream, ())
        self.assertEqual(_open_descriptors() - self.descriptors, set())

    def test_pumps_close_their_owned_descriptors_exactly_once(self) -> None:
        """Each pump closes both of its descriptors once and no peer end."""
        closed: list[int] = []
        closed_set: set[int] = set()
        real_close = bridge._close

        def record(fd: int) -> None:
            closed.append(fd)
            closed_set.add(fd)
            real_close(fd)

        raw_request = (
            f"POST {PATH} HTTP/1.1\r\n"
            "Host: bee\r\n"
            "Content-Length: 0\r\n"
            "\r\n"
        ).encode("ascii")
        raw_response = b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n"
        client_read, client_write = os.pipe()
        broker_read, broker_write = os.pipe()
        answer_read, answer_write = os.pipe()
        stdin_read, stdin_write = os.pipe()
        try:
            os.write(client_write, raw_request)
            real_close(client_write)
            closed_set.add(client_write)
            state: dict[str, Any] = {"forwarded": False, "extra": False}
            with patch.object(bridge, "_close", side_effect=record):
                bridge._pump_request(
                    client_read, broker_write, time.monotonic() + 1.0, state
                )
            self.assertTrue(state["forwarded"])
            self.assertCountEqual(closed, [client_read, broker_write])
            self.assertEqual(len(closed), len(set(closed)))
            self.assertEqual(os.read(broker_read, 65536), raw_request)

            os.write(answer_write, raw_response)
            real_close(answer_write)
            closed_set.add(answer_write)
            closed.clear()
            with patch.object(bridge, "_close", side_effect=record):
                bridge._pump_response(
                    answer_read, stdin_write, time.monotonic() + 1.0, {}
                )
            self.assertCountEqual(closed, [answer_read, stdin_write])
            self.assertEqual(len(closed), len(set(closed)))
            self.assertEqual(os.read(stdin_read, 65536), raw_response)
        finally:
            for fd in (
                client_read,
                client_write,
                broker_read,
                broker_write,
                answer_read,
                answer_write,
                stdin_read,
                stdin_write,
            ):
                if fd not in closed_set:
                    real_close(fd)

    def test_timed_broker_thread_does_not_close_reused_descriptors(self) -> None:
        """A timed join must leave descriptors owned by a live thread alone."""
        release = threading.Event()
        ready = threading.Event()
        done = threading.Event()
        holder: dict[str, Any] = {}
        closed: list[int] = []
        closed_lock = threading.Lock()
        real_close = bridge._close

        def record_close(fd: int) -> None:
            with closed_lock:
                closed.append(fd)
            real_close(fd)

        class FakeProcess:
            returncode = 0
            stderr = None

            def poll(self) -> int:
                ready.wait(timeout=2.0)
                return 0

        class FakeUpstream:
            port = 9292

            def summaries(self) -> tuple[object, ...]:
                return ()

        class FakeBroker:
            def __init__(self, policy: object) -> None:
                self.policy = policy

            @property
            def upstream_attempts(self) -> int:
                return 0

            def serve(self, reader_fd: int, writer_fd: int) -> None:
                bridge._close(reader_fd)
                bridge._close(writer_fd)
                reused: list[tuple[int, int]] = []
                targets = {reader_fd, writer_fd}
                try:
                    while not targets <= {fd for pair in reused for fd in pair}:
                        reused.append(os.pipe())
                    holder["reused"] = reused
                    holder["closed"] = targets
                    ready.set()
                    release.wait(timeout=2.0)
                finally:
                    for first, second in reused:
                        bridge._close(first)
                        bridge._close(second)
                    done.set()

        try:
            with (
                patch.object(bridge, "Broker", FakeBroker),
                patch.object(bridge, "_close", side_effect=record_close),
                patch.object(
                    bridge.subprocess, "Popen", return_value=FakeProcess()
                ),
                patch.object(bridge, "JOIN_WAIT_SECONDS", 0.2),
            ):
                outcome = bridge._run(
                    bridge.BridgeConfig(model=MODEL, marker=MARKER, timeout=5.0),
                    "pb-bridge-reuse-test",
                    "bwrap",
                    FakeUpstream(),
                    None,
                )

            reused = holder["reused"]
            self.assertIsInstance(reused, list)
            closed_numbers = holder["closed"]
            self.assertIsInstance(closed_numbers, set)
            self.assertTrue(
                closed_numbers <= {fd for pair in reused for fd in pair}
            )
            for first, second in reused:
                os.fstat(first)
                os.fstat(second)
            self.assertEqual(len(closed), len(set(closed)), closed)
            self.assertEqual(outcome.status, "failed")
        finally:
            release.set()
            if "reused" in holder:
                done.wait(timeout=5.0)

        self.assertTrue(done.wait(timeout=5.0))
        self.assertEqual(_open_descriptors() - self.descriptors, set())

    @requires_bwrap
    def test_worker_start_failure_cleans_every_index(self) -> None:
        """A failed worker start terminates the sandbox and closes fds."""
        worker_targets = (bridge._serve, bridge._pump_request, bridge._pump_response)
        real_start = threading.Thread.start

        def inject_at(fail_at: int) -> tuple[list[int], list[object], Any]:
            attempts = [0]
            started: list[object] = []

            def injected_start(thread: threading.Thread) -> None:
                target = getattr(thread, "_target", None)
                if target not in worker_targets:
                    real_start(thread)
                    return
                index = attempts[0]
                attempts[0] += 1
                if index == fail_at:
                    raise RuntimeError("injected worker start failure")
                real_start(thread)
                started.append(target)

            return attempts, started, injected_start

        for fail_at in (0, 1, 2):
            with self.subTest(fail_at=fail_at):
                attempts, started, injected_start = inject_at(fail_at)
                with patch.object(threading.Thread, "start", injected_start):
                    outcome = bridge.run_bridge(
                        bridge.BridgeConfig(model=MODEL, marker=MARKER)
                    )
                self.addCleanup(self.assertNoLeftovers, outcome.run_token)
                self.assertEqual(outcome.status, "failed")
                self.assertEqual(outcome.reason, "a bridge worker could not start")
                self.assertFalse(outcome.forwarded)
                self.assertEqual(outcome.upstream, ())
                self.assertEqual(outcome.upstream_attempts, 0)
                self.assertEqual(len(started), fail_at)
                self.assertEqual(attempts[0], fail_at + 1)
                self.assertNoLeftovers(outcome.run_token)

    def test_start_failure_leaves_reused_started_descriptors_alone(self) -> None:
        """A failed later start must not close fds another owner reused."""
        ready = threading.Event()
        release = threading.Event()
        done = threading.Event()
        holder: dict[str, Any] = {}
        closed: list[int] = []
        closed_lock = threading.Lock()
        real_close = bridge._close

        def record_close(fd: int) -> None:
            with closed_lock:
                closed.append(fd)
            real_close(fd)

        class FakeStderr:
            closed = False

            def close(self) -> None:
                self.closed = True

        fake_stderr = FakeStderr()

        class FakeProcess:
            returncode = 0
            stderr = fake_stderr

            def poll(self) -> int:
                return 0

            def wait(self, timeout: float | None = None) -> int:
                return 0

        class FakeUpstream:
            port = 9292

            def summaries(self) -> tuple[object, ...]:
                return ()

        class FakeBroker:
            def __init__(self, policy: object) -> None:
                self.policy = policy

            @property
            def upstream_attempts(self) -> int:
                return 0

            def serve(self, reader_fd: int, writer_fd: int) -> None:
                bridge._close(reader_fd)
                bridge._close(writer_fd)
                reused: list[tuple[int, int]] = []
                targets = {reader_fd, writer_fd}
                try:
                    while not targets <= {fd for pair in reused for fd in pair}:
                        reused.append(os.pipe())
                    holder["reused"] = reused
                    holder["closed"] = targets
                    ready.set()
                    release.wait(timeout=2.0)
                finally:
                    for first, second in reused:
                        bridge._close(first)
                        bridge._close(second)
                    done.set()

        worker_targets = (bridge._serve, bridge._pump_request, bridge._pump_response)
        attempts = [0]
        real_start = threading.Thread.start

        def injected_start(thread: threading.Thread) -> None:
            target = getattr(thread, "_target", None)
            if target in worker_targets:
                index = attempts[0]
                attempts[0] += 1
                if index == 1:
                    ready.wait(timeout=2.0)
                    raise RuntimeError("injected worker start failure")
            real_start(thread)

        try:
            with (
                patch.object(bridge, "Broker", FakeBroker),
                patch.object(bridge, "_close", side_effect=record_close),
                patch.object(
                    bridge.subprocess, "Popen", return_value=FakeProcess()
                ),
                patch.object(threading.Thread, "start", injected_start),
                patch.object(bridge, "JOIN_WAIT_SECONDS", 0.2),
            ):
                outcome = bridge._run(
                    bridge.BridgeConfig(model=MODEL, marker=MARKER, timeout=5.0),
                    "pb-bridge-start-reuse-test",
                    "bwrap",
                    FakeUpstream(),
                    None,
                )
            self.assertEqual(outcome.status, "failed")
            self.assertEqual(outcome.reason, "a bridge worker could not start")
            self.assertEqual(attempts[0], 2)
            self.assertTrue(fake_stderr.closed)
            reused = holder["reused"]
            self.assertIsInstance(reused, list)
            for first, second in reused:
                os.fstat(first)
                os.fstat(second)
            self.assertEqual(len(closed), len(set(closed)), closed)
            self.assertEqual(len(closed), 8, closed)
        finally:
            release.set()
            if "reused" in holder:
                done.wait(timeout=5.0)

        self.assertTrue(done.wait(timeout=5.0))
        self.assertEqual(_open_descriptors() - self.descriptors, set())


if __name__ == "__main__":
    unittest.main()

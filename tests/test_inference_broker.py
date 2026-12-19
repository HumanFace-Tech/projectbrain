"""Offline tests for the single-use inference broker.

Every case runs against a fake loopback backend started inside the test
process. No test contacts a model, a provider, or any host outside
127.0.0.1, and no test proves that the peer on the pipe is contained, that
the upstream is a model, or that the approved snapshot is race-safe.
"""

from __future__ import annotations

import ast
import http.server
import io
import json
import logging
import os
import socket
import threading
import time
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

from projectbrain import inference_broker as broker_module
from projectbrain.inference_broker import (
    REASON_BUDGET_EXHAUSTED,
    REASON_CREDENTIALS_REJECTED,
    REASON_HOST_NOT_ALLOWED,
    REASON_INVALID_CONTENT_LENGTH,
    REASON_INVALID_JSON,
    REASON_MODEL_NOT_ALLOWED,
    REASON_UPSTREAM_INVALID,
    REASON_UPSTREAM_REDIRECT_REJECTED,
    Broker,
    BrokerPolicy,
)

MODEL = "test-model"
PATH = "/v1/chat/completions"
CLIENT_AUTHORITY = "bee"
UPSTREAM_HOST_HEADER = "bee"


class _FakeHandler(http.server.BaseHTTPRequestHandler):
    """A fake inference backend that records what the broker forwarded."""

    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        """Keep the fake backend silent."""
        return

    def _record(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        record: dict[str, Any] = {
            "method": self.command,
            "path": self.path,
            "headers": [(name, value) for name, value in self.headers.items()],
            "body": body,
        }
        cast(_FakeBackend, self.server).records.append(record)
        return record

    def do_POST(self) -> None:
        self._record()
        server = cast(_FakeBackend, self.server)
        if server.delay:
            time.sleep(server.delay)
        if server.mode == "redirect":
            self.send_response(302)
            self.send_header("Location", "http://127.0.0.1:9/redirected")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if server.mode == "chunked":
            payload = server.body
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            self.wfile.write(b"%x\r\n" % len(payload) + payload + b"\r\n0\r\n\r\n")
            return
        if server.mode == "encoded":
            payload = server.body
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        if server.mode == "truncated":
            payload = b'{"choices":'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload) + 32))
            self.end_headers()
            self.wfile.write(payload)
            self.close_connection = True
            return
        if server.mode == "large":
            payload = b"x" * (server.max_response_bytes + 1024)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        payload = server.body
        self.send_response(server.status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self) -> None:
        self._record()
        self.send_response(405)
        self.send_header("Content-Length", "0")
        self.end_headers()


class _FakeBackend(http.server.ThreadingHTTPServer):
    """A loopback-only fake backend with configurable behavior."""

    daemon_threads = True
    block_on_close = False
    allow_reuse_address = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _FakeHandler)
        self.records: list[dict[str, Any]] = []
        self.mode = "ok"
        self.body = b'{"choices":[]}'
        self.status = 200
        self.delay = 0.0
        self.max_response_bytes = 1_048_576

    def handle_error(self, request: Any, client_address: Any) -> None:
        """Ignore a client that disconnected before the fake replied."""
        return


def _parse_response(raw: bytes) -> tuple[int, dict[str, str], bytes]:
    """Split a raw response into its status, headers, and body."""
    head, _, body = raw.partition(b"\r\n\r\n")
    lines = head.decode("ascii").split("\r\n")
    status = int(lines[0].split(" ")[1])
    headers: dict[str, str] = {}
    for line in lines[1:]:
        name, _, value = line.partition(":")
        headers[name.strip().lower()] = value.strip()
    return status, headers, body


def _record_host(record: dict[str, Any]) -> str:
    """Return the `Host` header the fake backend received."""
    for name, value in record["headers"]:
        if name.lower() == "host":
            return value
    return ""


def _record_names(record: dict[str, Any]) -> set[str]:
    """Return the lowercased header names the fake backend received."""
    return {name.lower() for name, _value in record["headers"]}


class BrokerCase(unittest.TestCase):
    """Shared fixture: one fake loopback backend and one broker."""

    def setUp(self) -> None:
        self.backend = _FakeBackend()
        self.thread = threading.Thread(
            target=self.backend.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )
        self.thread.start()
        self.addCleanup(self._stop_backend)
        host, port = cast(tuple[str, int], self.backend.server_address)
        self.authority = f"{host}:{port}"
        self.policy = BrokerPolicy(
            upstream_host=host,
            upstream_port=port,
            upstream_path=PATH,
            model=MODEL,
            deadline_seconds=5.0,
        )
        self.broker = Broker(self.policy)

    def _stop_backend(self) -> None:
        self.backend.shutdown()
        self.backend.server_close()
        self.thread.join(timeout=10)

    def _request(
        self,
        path: str = PATH,
        method: str = "POST",
        body: bytes = b'{"model":"test-model","messages":[]}',
        host: str | None = None,
        headers: tuple[tuple[str, str], ...] = (),
        version: str = "HTTP/1.1",
        content_length: str | None = None,
        content_type: str | None = "application/json",
    ) -> bytes:
        """Build one raw HTTP request for the broker."""
        lines = [f"{method} {path} {version}"]
        if host is not None:
            lines.append(f"Host: {host}")
        if content_type is not None:
            lines.append(f"Content-Type: {content_type}")
        length = content_length if content_length is not None else str(len(body))
        lines.append(f"Content-Length: {length}")
        for name, value in headers:
            lines.append(f"{name}: {value}")
        head = ("\r\n".join(lines) + "\r\n\r\n").encode("ascii")
        return head + body

    def _valid(self, **overrides: Any) -> bytes:
        """Build a valid request with the pinned host."""
        overrides.setdefault("host", self.authority)
        return self._request(**overrides)


class ForwardingCase(BrokerCase):
    """The broker forwards exactly one pinned request and nothing else."""

    def test_forwards_pinned_request(self) -> None:
        body = b'{"model":"test-model","messages":[{"role":"user","content":"hi"}]}'
        status, headers, payload = _parse_response(self.broker.handle(self._valid(body=body)))
        self.assertEqual(status, 200)
        self.assertEqual(payload, b'{"choices":[]}')
        self.assertEqual(headers.get("content-length"), str(len(payload)))
        self.assertNotIn("transfer-encoding", headers)
        self.assertNotIn("location", headers)
        self.assertEqual(len(self.backend.records), 1)
        record = self.backend.records[0]
        self.assertEqual(record["method"], "POST")
        self.assertEqual(record["path"], PATH)
        self.assertEqual(record["body"], body)

    def test_does_not_forward_client_headers(self) -> None:
        self.broker.handle(self._valid(headers=(("X-Custom", "value"),)))
        names = {name.lower() for name, _ in self.backend.records[0]["headers"]}
        self.assertNotIn("x-custom", names)
        self.assertNotIn("authorization", names)
        self.assertNotIn("cookie", names)
        self.assertNotIn("proxy-authorization", names)

    def test_rejects_wrong_method(self) -> None:
        status, _, _ = _parse_response(self.broker.handle(self._valid(method="GET")))
        self.assertEqual(status, 405)
        self.assertEqual(self.backend.records, [])

    def test_rejects_wrong_path(self) -> None:
        status, _, _ = _parse_response(self.broker.handle(self._valid(path="/v1/models")))
        self.assertEqual(status, 404)
        self.assertEqual(self.backend.records, [])

    def test_rejects_wrong_host(self) -> None:
        status, _, _ = _parse_response(
            self.broker.handle(self._valid(host="127.0.0.1:1"))
        )
        self.assertEqual(status, 400)
        self.assertEqual(self.backend.records, [])

    def test_rejects_missing_host(self) -> None:
        status, _, _ = _parse_response(self.broker.handle(self._valid(host=None)))
        self.assertEqual(status, 400)
        self.assertEqual(self.backend.records, [])

    def test_rejects_wrong_model(self) -> None:
        body = b'{"model":"other-model","messages":[]}'
        status, _, payload = _parse_response(self.broker.handle(self._valid(body=body)))
        self.assertEqual(status, 400)
        self.assertIn(REASON_MODEL_NOT_ALLOWED, payload.decode("utf-8"))
        self.assertEqual(self.backend.records, [])

    def test_rejects_missing_model(self) -> None:
        status, _, _ = _parse_response(
            self.broker.handle(self._valid(body=b'{"messages":[]}'))
        )
        self.assertEqual(status, 400)
        self.assertEqual(self.backend.records, [])

    def test_rejects_streaming(self) -> None:
        body = b'{"model":"test-model","messages":[],"stream":true}'
        status, _, _ = _parse_response(self.broker.handle(self._valid(body=body)))
        self.assertEqual(status, 400)
        self.assertEqual(self.backend.records, [])

    def test_rejects_duplicate_json_keys(self) -> None:
        body = b'{"model":"other-model","model":"test-model"}'
        status, _, _ = _parse_response(self.broker.handle(self._valid(body=body)))
        self.assertEqual(status, 400)
        self.assertEqual(self.backend.records, [])


class HostAuthorityCase(BrokerCase):
    """The client authority is exact and the upstream `Host` is fixed."""

    def _named_policy(self, **overrides: Any) -> BrokerPolicy:
        """Return a policy pinned to the fake backend with named authorities."""
        options: dict[str, Any] = {
            "upstream_host": self.policy.upstream_host,
            "upstream_port": self.policy.upstream_port,
            "upstream_path": PATH,
            "model": MODEL,
            "deadline_seconds": 5.0,
        }
        options.update(overrides)
        return BrokerPolicy(**options)

    def test_approved_client_authority_is_forwarded_with_the_fixed_host(self) -> None:
        policy = self._named_policy(
            client_authority=CLIENT_AUTHORITY,
            upstream_host_header=UPSTREAM_HOST_HEADER,
        )
        broker = Broker(policy)
        status, _, _ = _parse_response(
            broker.handle(self._request(host=CLIENT_AUTHORITY))
        )
        self.assertEqual(status, 200)
        self.assertEqual(len(self.backend.records), 1)
        self.assertEqual(_record_host(self.backend.records[0]), UPSTREAM_HOST_HEADER)
        self.assertEqual(broker.upstream_attempts, 1)

    def test_wrong_client_authority_is_rejected_before_the_outbound_call(self) -> None:
        policy = self._named_policy(
            client_authority=CLIENT_AUTHORITY,
            upstream_host_header=UPSTREAM_HOST_HEADER,
        )
        for host in (
            "evil.example",
            "bee.evil.example",
            "evil.example:9292",
            "bee:9292",
            "BEE",
            "bee.",
        ):
            with self.subTest(host=host):
                broker = Broker(policy)
                status, _, payload = _parse_response(
                    broker.handle(self._request(host=host))
                )
                self.assertEqual(status, 400)
                self.assertIn(REASON_HOST_NOT_ALLOWED, payload.decode("utf-8"))
                self.assertEqual(self.backend.records, [])
                self.assertEqual(broker.upstream_attempts, 0)

    def test_a_malicious_client_host_is_rejected_before_the_outbound_call(self) -> None:
        policy = self._named_policy(
            client_authority=CLIENT_AUTHORITY,
            upstream_host_header=UPSTREAM_HOST_HEADER,
        )
        for host in (
            "bee@evil.example",
            "bee evil.example",
            "bee/../evil",
            "bee?evil",
            "bee#evil",
            "bee,evil.example",
            "http://bee",
            "",
        ):
            with self.subTest(host=host):
                broker = Broker(policy)
                status, _, payload = _parse_response(
                    broker.handle(self._request(host=host))
                )
                self.assertEqual(status, 400)
                self.assertIn(REASON_HOST_NOT_ALLOWED, payload.decode("utf-8"))
                self.assertEqual(self.backend.records, [])
                self.assertEqual(broker.upstream_attempts, 0)

    def test_an_injected_host_line_is_rejected_before_the_outbound_call(self) -> None:
        policy = self._named_policy(
            client_authority=CLIENT_AUTHORITY,
            upstream_host_header=UPSTREAM_HOST_HEADER,
        )
        body = b'{"model":"test-model","messages":[]}'
        raw = (
            b"POST "
            + PATH.encode()
            + b" HTTP/1.1\r\nHost: evil.example\r\nX-Injected: 1\r\n"
            + b"Content-Type: application/json\r\nContent-Length: "
            + str(len(body)).encode()
            + b"\r\n\r\n"
            + body
        )
        broker = Broker(policy)
        status, _, _ = _parse_response(broker.handle(raw))
        self.assertEqual(status, 400)
        self.assertEqual(self.backend.records, [])
        self.assertEqual(broker.upstream_attempts, 0)

    def test_a_smuggled_client_header_is_dropped(self) -> None:
        policy = self._named_policy(
            client_authority=CLIENT_AUTHORITY,
            upstream_host_header=UPSTREAM_HOST_HEADER,
        )
        body = b'{"model":"test-model","messages":[]}'
        raw = (
            b"POST "
            + PATH.encode()
            + b" HTTP/1.1\r\nHost: bee\r\nX-Injected: 1\r\n"
            + b"Content-Type: application/json\r\nContent-Length: "
            + str(len(body)).encode()
            + b"\r\n\r\n"
            + body
        )
        broker = Broker(policy)
        status, _, _ = _parse_response(broker.handle(raw))
        self.assertEqual(status, 200)
        record = self.backend.records[0]
        self.assertNotIn("x-injected", _record_names(record))
        self.assertEqual(_record_host(record), UPSTREAM_HOST_HEADER)

    def test_the_upstream_host_is_fixed_and_not_copied_from_the_client(self) -> None:
        policy = self._named_policy(
            client_authority=CLIENT_AUTHORITY,
            upstream_host_header="backend.internal",
        )
        broker = Broker(policy)
        status, _, _ = _parse_response(
            broker.handle(self._request(host=CLIENT_AUTHORITY))
        )
        self.assertEqual(status, 200)
        self.assertEqual(_record_host(self.backend.records[0]), "backend.internal")

    def test_the_connect_address_stays_numeric(self) -> None:
        policy = self._named_policy(
            client_authority=CLIENT_AUTHORITY,
            upstream_host_header=UPSTREAM_HOST_HEADER,
        )
        broker = Broker(policy)
        resolved: list[Any] = []
        real = socket.getaddrinfo

        def spy(host: Any, *args: Any, **kwargs: Any) -> Any:
            resolved.append(host)
            return real(host, *args, **kwargs)

        with patch("socket.getaddrinfo", side_effect=spy):
            status, _, _ = _parse_response(
                broker.handle(self._request(host=CLIENT_AUTHORITY))
            )
        self.assertEqual(status, 200)
        self.assertTrue(resolved)
        self.assertEqual({str(host) for host in resolved}, {"127.0.0.1"})

    def test_the_numeric_default_stays_backward_compatible(self) -> None:
        policy = self._named_policy()
        self.assertEqual(policy.client_authority, self.authority)
        self.assertEqual(policy.upstream_host_header, self.authority)
        broker = Broker(policy)
        status, _, _ = _parse_response(broker.handle(self._request(host=self.authority)))
        self.assertEqual(status, 200)
        self.assertEqual(_record_host(self.backend.records[0]), self.authority)


class MalformedRequestCase(BrokerCase):
    """Malformed, ambiguous, or oversized requests fail closed."""

    def _malformed(self) -> list[tuple[str, bytes, int]]:
        authority = self.authority
        valid_body = b'{"model":"test-model","messages":[]}'
        return [
            ("missing version", b"POST " + PATH.encode() + b"\r\n\r\n", 400),
            ("wrong version", self._valid(version="HTTP/1.0"), 400),
            ("http2 preface", b"PRI * HTTP/2.0\r\n\r\n", 400),
            ("absolute target", self._valid(path=f"http://{authority}{PATH}"), 404),
            ("query string", self._valid(path=f"{PATH}?model=other"), 404),
            ("duplicate host", self._valid(headers=(("Host", "127.0.0.1:1"),)), 400),
            (
                "duplicate content length",
                self._valid(headers=(("Content-Length", "2"),)),
                400,
            ),
            ("non numeric length", self._valid(content_length="two"), 400),
            ("negative length", self._valid(content_length="-2"), 400),
            ("zero length", self._valid(content_length="0", body=b""), 400),
            ("padded length", self._valid(content_length="02"), 400),
            (
                "chunked transfer encoding",
                self._valid(headers=(("Transfer-Encoding", "chunked"),)),
                400,
            ),
            (
                "identity transfer encoding",
                self._valid(headers=(("Transfer-Encoding", "identity"),)),
                400,
            ),
            ("missing content type", self._valid(content_type=None), 415),
            ("wrong content type", self._valid(content_type="text/plain"), 415),
            (
                "expect header",
                self._valid(headers=(("Expect", "100-continue"),)),
                400,
            ),
            (
                "authorization header",
                self._valid(headers=(("Authorization", "Bearer secret"),)),
                400,
            ),
            (
                "proxy authorization header",
                self._valid(headers=(("Proxy-Authorization", "Basic secret"),)),
                400,
            ),
            ("cookie header", self._valid(headers=(("Cookie", "session=secret"),)), 400),
            (
                "folded header",
                b"POST " + PATH.encode() + b" HTTP/1.1\r\nHost: " + authority.encode()
                + b"\r\nX-Folded: one\r\n  two\r\nContent-Length: 2\r\n\r\n{}",
                400,
            ),
            (
                "bare line feed",
                b"POST " + PATH.encode() + b" HTTP/1.1\nHost: " + authority.encode()
                + b"\nContent-Length: 2\r\n\r\n{}",
                400,
            ),
            (
                "space before colon",
                b"POST " + PATH.encode() + b" HTTP/1.1\r\nHost : " + authority.encode()
                + b"\r\nContent-Length: 2\r\n\r\n{}",
                400,
            ),
            (
                "short body",
                b"POST " + PATH.encode() + b" HTTP/1.1\r\nHost: " + authority.encode()
                + b"\r\nContent-Type: application/json\r\nContent-Length: 40\r\n\r\n{}",
                400,
            ),
            (
                "long body",
                b"POST " + PATH.encode() + b" HTTP/1.1\r\nHost: " + authority.encode()
                + b"\r\nContent-Type: application/json\r\nContent-Length: 2\r\n\r\n"
                + valid_body,
                400,
            ),
            ("invalid json", self._valid(body=b"not json"), 400),
            ("json array", self._valid(body=b"[]"), 400),
            ("empty body", self._valid(body=b""), 400),
        ]

    def test_malformed_requests_fail_closed(self) -> None:
        for name, raw, expected in self._malformed():
            with self.subTest(case=name):
                status, _, _payload = _parse_response(self.broker.handle(raw))
                self.assertEqual(status, expected)
                self.assertEqual(self.backend.records, [])

    def test_oversized_body_is_rejected(self) -> None:
        body = b'{"model":"test-model","messages":[],"padding":"' + b"x" * 300_000 + b'"}'
        status, _, _ = _parse_response(self.broker.handle(self._valid(body=body)))
        self.assertEqual(status, 413)
        self.assertEqual(self.backend.records, [])

    def test_an_oversized_body_does_not_consume_the_budget(self) -> None:
        """A refused body never reserves the one upstream request."""
        body = b'{"model":"test-model","messages":[],"padding":"' + b"x" * 300_000 + b'"}'
        status, _, _ = _parse_response(self.broker.handle(self._valid(body=body)))
        self.assertEqual(status, 413)
        self.assertEqual(self.broker.upstream_attempts, 0)
        status, _, _ = _parse_response(self.broker.handle(self._valid()))
        self.assertEqual(status, 200)
        self.assertEqual(len(self.backend.records), 1)
        self.assertEqual(self.broker.upstream_attempts, 1)

    def test_an_adversarial_nested_body_is_refused(self) -> None:
        """A body the parser cannot handle is refused, not raised."""
        body = b"[" * 20_000 + b"]" * 20_000
        status, _, payload = _parse_response(self.broker.handle(self._valid(body=body)))
        self.assertEqual(status, 400)
        self.assertIn(REASON_INVALID_JSON, payload.decode("utf-8"))
        self.assertEqual(self.backend.records, [])
        self.assertEqual(self.broker.upstream_attempts, 0)

    def test_oversized_head_is_rejected(self) -> None:
        raw = self._valid(headers=(("X-Padding", "y" * 20_000),))
        status, _, _ = _parse_response(self.broker.handle(raw))
        self.assertEqual(status, 431)
        self.assertEqual(self.backend.records, [])

    def test_an_overlong_content_length_is_refused(self) -> None:
        raw = self._valid(content_length="9" * 5000, body=b"{}")
        status, _, payload = _parse_response(self.broker.handle(raw))
        self.assertEqual(status, 400)
        self.assertIn(REASON_INVALID_CONTENT_LENGTH, payload.decode("utf-8"))
        self.assertEqual(self.backend.records, [])
        self.assertEqual(self.broker.upstream_attempts, 0)


class BudgetCase(BrokerCase):
    """The broker reserves one upstream request and never more."""

    def test_second_request_is_refused(self) -> None:
        first = _parse_response(self.broker.handle(self._valid()))[0]
        second_status, _, payload = _parse_response(self.broker.handle(self._valid()))
        self.assertEqual(first, 200)
        self.assertEqual(second_status, 503)
        self.assertIn(REASON_BUDGET_EXHAUSTED, payload.decode("utf-8"))
        self.assertEqual(len(self.backend.records), 1)
        self.assertEqual(self.broker.upstream_attempts, 1)

    def test_refused_request_still_answers(self) -> None:
        self.broker.handle(self._valid())
        status, _, payload = _parse_response(self.broker.handle(self._valid()))
        self.assertEqual(status, 503)
        self.assertTrue(payload)

    def test_rejected_request_does_not_consume_the_budget(self) -> None:
        status, _, _ = _parse_response(self.broker.handle(self._valid(method="GET")))
        self.assertEqual(status, 405)
        self.assertEqual(self.broker.upstream_attempts, 0)
        status, _, _ = _parse_response(self.broker.handle(self._valid()))
        self.assertEqual(status, 200)
        self.assertEqual(len(self.backend.records), 1)

    def test_concurrent_requests_forward_once(self) -> None:
        raw = self._valid()
        barrier = threading.Barrier(6)
        statuses: list[int] = []
        lock = threading.Lock()

        def worker() -> None:
            barrier.wait()
            status = _parse_response(self.broker.handle(raw))[0]
            with lock:
                statuses.append(status)

        threads = [threading.Thread(target=worker) for _ in range(6)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        self.assertEqual(len(statuses), 6)
        self.assertEqual(statuses.count(200), 1)
        self.assertEqual(statuses.count(503), 5)
        self.assertEqual(len(self.backend.records), 1)
        self.assertEqual(self.broker.upstream_attempts, 1)


class UpstreamCase(BrokerCase):
    """The broker fails closed on upstream redirects, bounds, and delays."""

    def test_rejects_upstream_redirect(self) -> None:
        self.backend.mode = "redirect"
        status, headers, payload = _parse_response(self.broker.handle(self._valid()))
        self.assertEqual(status, 502)
        self.assertIn(REASON_UPSTREAM_REDIRECT_REJECTED, payload.decode("utf-8"))
        self.assertNotIn("location", headers)
        self.assertEqual(len(self.backend.records), 1)

    def test_rejects_oversized_upstream_response(self) -> None:
        self.backend.mode = "large"
        self.backend.max_response_bytes = 1024
        policy = BrokerPolicy(
            upstream_host=self.policy.upstream_host,
            upstream_port=self.policy.upstream_port,
            upstream_path=PATH,
            model=MODEL,
            deadline_seconds=5.0,
            max_response_bytes=1024,
        )
        broker = Broker(policy)
        status, _, _ = _parse_response(broker.handle(self._valid()))
        self.assertEqual(status, 502)
        self.assertEqual(len(self.backend.records), 1)

    def test_upstream_deadline_is_enforced(self) -> None:
        self.backend.delay = 3.0
        policy = BrokerPolicy(
            upstream_host=self.policy.upstream_host,
            upstream_port=self.policy.upstream_port,
            upstream_path=PATH,
            model=MODEL,
            deadline_seconds=0.5,
        )
        broker = Broker(policy)
        start = time.monotonic()
        status, _, payload = _parse_response(broker.handle(self._valid()))
        elapsed = time.monotonic() - start
        self.assertEqual(status, 504)
        self.assertLess(elapsed, 2.0)
        self.assertTrue(payload)

    def test_reframes_chunked_upstream_response(self) -> None:
        self.backend.mode = "chunked"
        self.backend.body = b'{"choices":[{"text":"ok"}]}'
        status, headers, payload = _parse_response(self.broker.handle(self._valid()))
        self.assertEqual(status, 200)
        self.assertEqual(payload, b'{"choices":[{"text":"ok"}]}')
        self.assertEqual(headers.get("content-length"), str(len(payload)))
        self.assertNotIn("transfer-encoding", headers)

    def test_rejects_encoded_upstream_response(self) -> None:
        self.backend.mode = "encoded"
        status, _, _ = _parse_response(self.broker.handle(self._valid()))
        self.assertEqual(status, 502)
        self.assertEqual(len(self.backend.records), 1)

    def test_rejects_truncated_content_length_response(self) -> None:
        self.backend.mode = "truncated"
        status, _, payload = _parse_response(self.broker.handle(self._valid()))
        self.assertEqual(status, 502)
        self.assertIn(REASON_UPSTREAM_INVALID, payload.decode("utf-8"))
        self.assertEqual(len(self.backend.records), 1)

    def test_unreachable_upstream_is_reported(self) -> None:
        policy = BrokerPolicy(
            upstream_host="127.0.0.1",
            upstream_port=9,
            upstream_path=PATH,
            model=MODEL,
            deadline_seconds=5.0,
        )
        broker = Broker(policy)
        status, _, payload = _parse_response(
            broker.handle(self._valid(host="127.0.0.1:9"))
        )
        self.assertEqual(status, 502)
        self.assertTrue(payload)


class PrivacyCase(BrokerCase):
    """The broker logs no payload data and carries no credentials."""

    def test_logs_no_request_or_response_data(self) -> None:
        sentinel = "SENTINEL-PRIVATE-DATA-9c1f"
        self.backend.body = json.dumps({"echo": sentinel}).encode("utf-8")
        body = json.dumps(
            {"model": MODEL, "messages": [{"role": "user", "content": sentinel}]}
        ).encode("utf-8")
        records: list[logging.LogRecord] = []

        class _Capture(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                records.append(record)

        handler = _Capture()
        root = logging.getLogger()
        previous_level = root.level
        root.addHandler(handler)
        root.setLevel(logging.DEBUG)
        stderr = io.StringIO()
        try:
            with redirect_stderr(stderr):
                response = self.broker.handle(self._valid(body=body))
        finally:
            root.removeHandler(handler)
            root.setLevel(previous_level)
        self.assertEqual(_parse_response(response)[0], 200)
        self.assertNotIn(sentinel, stderr.getvalue())
        for record in records:
            self.assertNotIn(sentinel, record.getMessage())
        self.assertFalse(hasattr(broker_module, "logging"))

    def test_error_response_does_not_echo_request_data(self) -> None:
        sentinel = "SENTINEL-PRIVATE-DATA-4b7e"
        body = json.dumps({"model": "other-model", "note": sentinel}).encode("utf-8")
        status, _, payload = _parse_response(self.broker.handle(self._valid(body=body)))
        self.assertEqual(status, 400)
        self.assertNotIn(sentinel, payload.decode("utf-8"))

    def test_credential_headers_are_rejected(self) -> None:
        for name, value in (
            ("Authorization", "Bearer secret-token"),
            ("Proxy-Authorization", "Basic secret-token"),
            ("Cookie", "session=secret-token"),
            ("X-Api-Key", "secret-token"),
        ):
            with self.subTest(header=name):
                status, _, payload = _parse_response(
                    self.broker.handle(self._valid(headers=((name, value),)))
                )
                self.assertEqual(status, 400)
                self.assertIn(REASON_CREDENTIALS_REJECTED, payload.decode("utf-8"))
        self.assertEqual(self.backend.records, [])

    def test_environment_proxy_is_not_used(self) -> None:
        trap = "http://127.0.0.1:9"
        environment = {
            "HTTP_PROXY": trap,
            "http_proxy": trap,
            "ALL_PROXY": trap,
            "all_proxy": trap,
            "HTTPS_PROXY": trap,
            "https_proxy": trap,
            "NO_PROXY": "",
            "no_proxy": "",
        }
        with patch.dict(os.environ, environment):
            status, _, _ = _parse_response(self.broker.handle(self._valid()))
        self.assertEqual(status, 200)
        self.assertEqual(len(self.backend.records), 1)


class PipeCase(BrokerCase):
    """The broker serves one request over a pipe."""

    def test_serves_one_request_over_a_pipe(self) -> None:
        request_read, request_write = os.pipe()
        response_read, response_write = os.pipe()
        outcomes: list[Any] = []

        def run() -> None:
            outcomes.append(self.broker.serve(request_read, response_write))

        thread = threading.Thread(target=run)
        thread.start()
        os.write(request_write, self._valid())
        os.close(request_write)
        chunks: list[bytes] = []
        while True:
            chunk = os.read(response_read, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        thread.join(timeout=10)
        os.close(response_read)
        status, headers, payload = _parse_response(b"".join(chunks))
        self.assertEqual(status, 200)
        self.assertEqual(payload, b'{"choices":[]}')
        self.assertEqual(headers.get("content-length"), str(len(payload)))
        self.assertEqual(outcomes[0].status, 200)
        self.assertTrue(outcomes[0].forwarded)
        self.assertEqual(len(self.backend.records), 1)

    def test_pipe_write_respects_the_deadline(self) -> None:
        self.backend.body = b'{"choices":[]}' + b"x" * 200_000
        policy = BrokerPolicy(
            upstream_host=self.policy.upstream_host,
            upstream_port=self.policy.upstream_port,
            upstream_path=PATH,
            model=MODEL,
            deadline_seconds=0.5,
        )
        broker = Broker(policy)
        request_read, request_write = os.pipe()
        response_read, response_write = os.pipe()
        outcomes: list[Any] = []

        def run() -> None:
            outcomes.append(broker.serve(request_read, response_write))

        thread = threading.Thread(target=run)
        thread.start()
        os.write(request_write, self._valid())
        os.close(request_write)
        thread.join(timeout=10)
        os.close(response_read)
        self.assertEqual(outcomes[0].status, 504)
        self.assertFalse(outcomes[0].forwarded)

    def test_pipe_rejects_a_malformed_request(self) -> None:
        request_read, request_write = os.pipe()
        response_read, response_write = os.pipe()
        outcomes: list[Any] = []

        def run() -> None:
            outcomes.append(self.broker.serve(request_read, response_write))

        thread = threading.Thread(target=run)
        thread.start()
        os.write(request_write, b"POST " + PATH.encode() + b"\r\n\r\n")
        os.close(request_write)
        chunks: list[bytes] = []
        while True:
            chunk = os.read(response_read, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        thread.join(timeout=10)
        os.close(response_read)
        status, _, _ = _parse_response(b"".join(chunks))
        self.assertEqual(status, 400)
        self.assertFalse(outcomes[0].forwarded)
        self.assertEqual(self.backend.records, [])

    def test_pipe_rejects_a_second_request(self) -> None:
        request_read, request_write = os.pipe()
        response_read, response_write = os.pipe()
        outcomes: list[Any] = []

        def run() -> None:
            outcomes.append(self.broker.serve(request_read, response_write))

        thread = threading.Thread(target=run)
        thread.start()
        os.write(request_write, self._valid() + self._valid())
        os.close(request_write)
        chunks: list[bytes] = []
        while True:
            chunk = os.read(response_read, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        thread.join(timeout=10)
        os.close(response_read)
        status, _, _ = _parse_response(b"".join(chunks))
        self.assertEqual(status, 400)
        self.assertEqual(self.backend.records, [])

    def test_pipe_refuses_an_adversarial_nested_body(self) -> None:
        """A nested body over a pipe is refused, not raised."""
        body = b"[" * 20_000 + b"]" * 20_000
        request_read, request_write = os.pipe()
        response_read, response_write = os.pipe()
        outcomes: list[Any] = []

        def run() -> None:
            outcomes.append(self.broker.serve(request_read, response_write))

        thread = threading.Thread(target=run)
        thread.start()
        os.write(request_write, self._valid(body=body))
        os.close(request_write)
        chunks: list[bytes] = []
        while True:
            chunk = os.read(response_read, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        thread.join(timeout=10)
        os.close(response_read)
        status, _, payload = _parse_response(b"".join(chunks))
        self.assertEqual(status, 400)
        self.assertIn(REASON_INVALID_JSON, payload.decode("utf-8"))
        self.assertEqual(outcomes[0].forwarded, False)
        self.assertEqual(self.broker.upstream_attempts, 0)
        self.assertEqual(self.backend.records, [])

    def test_pipe_refuses_an_overlong_content_length(self) -> None:
        request_read, request_write = os.pipe()
        response_read, response_write = os.pipe()
        outcomes: list[Any] = []

        def run() -> None:
            outcomes.append(self.broker.serve(request_read, response_write))

        thread = threading.Thread(target=run)
        thread.start()
        os.write(request_write, self._valid(content_length="9" * 5000, body=b"{}"))
        os.close(request_write)
        chunks: list[bytes] = []
        while True:
            chunk = os.read(response_read, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        thread.join(timeout=10)
        os.close(response_read)
        status, _, payload = _parse_response(b"".join(chunks))
        self.assertEqual(status, 400)
        self.assertIn(REASON_INVALID_CONTENT_LENGTH, payload.decode("utf-8"))
        self.assertFalse(outcomes[0].forwarded)
        self.assertEqual(self.broker.upstream_attempts, 0)
        self.assertEqual(self.backend.records, [])

    def test_serve_closes_its_descriptors_when_the_request_fails(self) -> None:
        """A failed request leaves no descriptor behind on the peer."""
        request_read, request_write = os.pipe()
        response_read, response_write = os.pipe()
        os.write(request_write, self._valid())
        os.close(request_write)
        with patch(
            "projectbrain.inference_broker._validate",
            side_effect=RuntimeError("the request could not be checked"),
        ), self.assertRaises(RuntimeError):
            self.broker.serve(request_read, response_write)
        for descriptor in (request_read, response_write):
            with self.assertRaises(OSError):
                os.fstat(descriptor)
        self.assertEqual(os.read(response_read, 1), b"")
        os.close(response_read)


class PolicyCase(unittest.TestCase):
    """A policy must pin a routable target and bounded limits."""

    def test_rejects_unpinned_host(self) -> None:
        with self.assertRaises(ValueError):
            BrokerPolicy(
                upstream_host="localhost",
                upstream_port=9292,
                upstream_path=PATH,
                model=MODEL,
            )

    def test_rejects_invalid_port(self) -> None:
        for port in (0, 65536, -1):
            with self.subTest(port=port), self.assertRaises(ValueError):
                BrokerPolicy(
                    upstream_host="127.0.0.1",
                    upstream_port=port,
                    upstream_path=PATH,
                    model=MODEL,
                )

    def test_rejects_relative_path(self) -> None:
        with self.assertRaises(ValueError):
            BrokerPolicy(
                upstream_host="127.0.0.1",
                upstream_port=9292,
                upstream_path="v1/chat",
                model=MODEL,
            )

    def test_rejects_non_text_upstream_host(self) -> None:
        for host in (1, True, False, None, b"127.0.0.1", ["127.0.0.1"]):
            with self.subTest(host=host), self.assertRaises(ValueError) as caught:
                BrokerPolicy(
                    upstream_host=host,
                    upstream_port=9292,
                    upstream_path=PATH,
                    model=MODEL,
                )
            self.assertEqual(str(caught.exception), "upstream_host must be an IP literal")

    def test_rejects_empty_model(self) -> None:
        with self.assertRaises(ValueError):
            BrokerPolicy(
                upstream_host="127.0.0.1",
                upstream_port=9292,
                upstream_path=PATH,
                model="",
            )

    def test_rejects_non_text_model(self) -> None:
        for model in (1, True, None, b"test-model", ["test-model"], {"test-model": 1}):
            with self.subTest(model=model), self.assertRaises(ValueError) as caught:
                BrokerPolicy(
                    upstream_host="127.0.0.1",
                    upstream_port=9292,
                    upstream_path=PATH,
                    model=model,
                )
            self.assertEqual(
                str(caught.exception),
                "model must be a short identifier without whitespace",
            )

    def test_rejects_malformed_upstream_path(self) -> None:
        for path in (
            None,
            1,
            b"/v1/chat",
            ["/v1/chat"],
            "",
            "v1/chat",
            "/v1/\x00",
            "/v1/\x1f",
            "/v1/\x7f",
            "/v1/caf\u00e9",
        ):
            with self.subTest(path=path), self.assertRaises(ValueError) as caught:
                BrokerPolicy(
                    upstream_host="127.0.0.1",
                    upstream_port=9292,
                    upstream_path=path,
                    model=MODEL,
                )
            self.assertEqual(
                str(caught.exception), "upstream_path must be an absolute path"
            )

    def test_rejects_non_numeric_or_non_finite_deadline(self) -> None:
        for deadline in (
            True,
            False,
            None,
            "5",
            [5],
            1 + 2j,
            float("nan"),
            float("inf"),
            float("-inf"),
            0,
            -1,
        ):
            with self.subTest(deadline=deadline), self.assertRaises(ValueError) as caught:
                BrokerPolicy(
                    upstream_host="127.0.0.1",
                    upstream_port=9292,
                    upstream_path=PATH,
                    model=MODEL,
                    deadline_seconds=deadline,
                )
            self.assertEqual(
                str(caught.exception), "deadline_seconds is out of bounds"
            )

    def test_rejects_non_integer_byte_bounds(self) -> None:
        for field in ("max_body_bytes", "max_response_bytes"):
            for value in (True, False, 1.0, "1024", None, 0, -1, 1_048_577, [1024]):
                options: dict[str, Any] = {
                    "upstream_host": "127.0.0.1",
                    "upstream_port": 9292,
                    "upstream_path": PATH,
                    "model": MODEL,
                }
                options[field] = value
                with self.subTest(field=field, value=value), self.assertRaises(
                    ValueError
                ) as caught:
                    BrokerPolicy(**options)
                self.assertEqual(str(caught.exception), f"{field} is out of bounds")

    def test_rejects_wide_deadline(self) -> None:
        with self.assertRaises(ValueError):
            BrokerPolicy(
                upstream_host="127.0.0.1",
                upstream_port=9292,
                upstream_path=PATH,
                model=MODEL,
                deadline_seconds=3600.0,
            )

    def test_authority_uses_brackets_for_ipv6(self) -> None:
        policy = BrokerPolicy(
            upstream_host="::1",
            upstream_port=9292,
            upstream_path=PATH,
            model=MODEL,
        )
        self.assertEqual(policy.authority, "[::1]:9292")

    def test_defaults_the_authorities_to_the_numeric_authority(self) -> None:
        policy = BrokerPolicy(
            upstream_host="127.0.0.1",
            upstream_port=9292,
            upstream_path=PATH,
            model=MODEL,
        )
        self.assertEqual(policy.client_authority, "127.0.0.1:9292")
        self.assertEqual(policy.upstream_host_header, "127.0.0.1:9292")

    def test_accepts_a_safe_named_authority(self) -> None:
        for authority in (
            "bee",
            "bee:9292",
            "bee.internal",
            "bee-api.internal:9292",
            "[::1]:9292",
            "127.0.0.1:9292",
        ):
            with self.subTest(authority=authority):
                policy = BrokerPolicy(
                    upstream_host="127.0.0.1",
                    upstream_port=9292,
                    upstream_path=PATH,
                    model=MODEL,
                    client_authority=authority,
                    upstream_host_header=authority,
                )
                self.assertEqual(policy.client_authority, authority)
                self.assertEqual(policy.upstream_host_header, authority)

    def test_rejects_an_unsafe_client_authority(self) -> None:
        for authority in (
            "bee\r\nX-Injected: 1",
            "bee\nX-Injected: 1",
            "bee\tX-Injected: 1",
            "user@bee",
            "http://bee",
            "bee evil",
            "bee/../x",
            "bee?x",
            "bee#x",
            "bee,evil",
            "bee;evil",
            "bee:0",
            "bee:99999",
            "bee:port",
            "[::1",
            "[bee]",
            "b" * 300,
        ):
            with self.subTest(authority=authority), self.assertRaises(ValueError):
                BrokerPolicy(
                    upstream_host="127.0.0.1",
                    upstream_port=9292,
                    upstream_path=PATH,
                    model=MODEL,
                    client_authority=authority,
                )

    def test_rejects_an_unsafe_upstream_host_header(self) -> None:
        for authority in (
            "bee\r\nX-Injected: 1",
            "user@bee",
            "http://bee",
            "bee evil",
            "bee/../x",
            "bee:99999",
        ):
            with self.subTest(authority=authority), self.assertRaises(ValueError):
                BrokerPolicy(
                    upstream_host="127.0.0.1",
                    upstream_port=9292,
                    upstream_path=PATH,
                    model=MODEL,
                    upstream_host_header=authority,
                )


class IsolationCase(unittest.TestCase):
    """Static source guard only; it is not runtime or harness isolation proof."""

    def test_no_other_package_module_imports_the_broker(self) -> None:
        package = Path(broker_module.__file__).resolve().parent
        importers: list[str] = []
        for path in sorted(package.rglob("*.py")):
            if path.name == "inference_broker.py" and path.parent == package:
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                names: list[str] = []
                if isinstance(node, ast.Import):
                    names = [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    prefix = f"{node.module}." if node.module else ""
                    names = [node.module] if node.module else []
                    names.extend(f"{prefix}{alias.name}" for alias in node.names)
                if any(
                    name in ("inference_broker", "projectbrain.inference_broker")
                    or name.startswith(
                        ("inference_broker.", "projectbrain.inference_broker.")
                    )
                    for name in names
                ):
                    importers.append(f"{path}:{node.lineno}")
        self.assertEqual(importers, [])


if __name__ == "__main__":
    unittest.main()

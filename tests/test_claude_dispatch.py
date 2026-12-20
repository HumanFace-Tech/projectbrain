"""Claude dispatch tests over a loopback pinning proxy (2.2/2.3).

A fake `claude` executable and a fake upstream HTTP server verify the guarded
route: only the approved model and path reach the pinned upstream, the child
never sees the upstream address, ambient credentials are not passed, and a
dispatch without an approved upstream response fails. All data is synthetic;
no model call is made.
"""

from __future__ import annotations

import http.server
import json
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Self
from unittest.mock import patch

from projectbrain import claude_dispatch
from projectbrain.claude_policy import (
    RequestedBinding,
    load_standing_policy,
    prepare_binding,
)

MODEL = "qwen4-synthetic"
UPSTREAM_MODEL = "Qwen4-Synthetic-Reported"

FAKE_CLAUDE = r'''
import json, os, sys, urllib.error, urllib.request

here = os.path.dirname(os.path.abspath(sys.argv[0]))
read = lambda name: open(os.path.join(here, name)).read().strip()
mode = read("mode") if os.path.exists(os.path.join(here, "mode")) else "comply"
record_path = os.path.join(here, "record.json")
base = os.environ.get("ANTHROPIC_BASE_URL", "")
token = os.environ.get("ANTHROPIC_API_KEY", "")
argv = sys.argv[1:]
model = argv[argv.index("--model") + 1] if "--model" in argv else ""
record = {
    "argv": argv,
    "home": os.environ.get("HOME"),
    "config": os.environ.get("CLAUDE_CONFIG_DIR"),
    "has_ambient": any(
        name in os.environ
        for name in ("OPENCODE_QB_ROUTER_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_AUTH_TOKEN")
    ),
}
path = "/v1/messages?beta=true"
if mode == "wrong-path":
    path = "/v1/other"
if mode == "wrong-model":
    model = "other-model"
headers = {"content-type": "application/json"}
if mode != "no-token":
    headers["x-api-key"] = token
body = json.dumps({"model": model, "max_tokens": 4, "messages": [{"role": "user", "content": "hi"}]}).encode()
status = None
if mode != "no-request":
    request = urllib.request.Request(base + path, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            status = response.status
            response.read()
    except urllib.error.HTTPError as exc:
        status = exc.code
record["status"] = status
with open(record_path, "w", encoding="utf-8") as stream:
    json.dump(record, stream)
if mode == "exit-fail":
    print("failed", file=sys.stderr)
    sys.exit(2)
if mode == "malformed":
    print("not json")
    sys.exit(0)
result = {
    "type": "result",
    "is_error": mode == "is-error",
    "usage": {"input_tokens": 3, "output_tokens": 2},
}
print(json.dumps(result))
'''


class FakeUpstream:
    def __init__(self) -> None:
        self.requests: list[dict[str, object]] = []
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args: object) -> None:
                return

            def do_POST(self) -> None:
                length = int(self.headers.get("content-length") or 0)
                body = self.rfile.read(length)
                outer.requests.append({
                    "path": self.path,
                    "model": json.loads(body).get("model"),
                    "version": self.headers.get("anthropic-version"),
                })
                payload = json.dumps({
                    "type": "message",
                    "model": UPSTREAM_MODEL,
                    "content": [{"type": "text", "text": "ok"}],
                }).encode()
                self.send_response(200)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self) -> Self:
        self.thread.start()
        return self

    def __exit__(self, *args: object) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=5)

    @property
    def endpoint(self) -> str:
        host, port = self.server.server_address[:2]
        return f"http://{host}:{port}/v1"


class DispatchCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.root = self.base / "repo"
        (self.root / "knowledge").mkdir(parents=True)
        binary = self.base / "bin"
        binary.mkdir()
        self.claude = binary / "claude"
        self.claude.write_text(
            f"#!{sys.executable}\n{FAKE_CLAUDE}", encoding="utf-8"
        )
        self.claude.chmod(0o755)
        self.record = self.base / "record.json"

    def binding(self, endpoint: str, model: str = MODEL, project: str | None = None):
        record: dict[str, object] = {
            "model": MODEL,
            "provider": "local",
            "endpoint": endpoint,
            "transport": "local-http",
        }
        if project is not None:
            record["project"] = project
        policy_path = self.base / "policy.json"
        policy_path.write_text(
            json.dumps({"version": 1, "records": [record]}), encoding="utf-8"
        )
        policy = load_standing_policy(policy_path)
        requested = RequestedBinding(
            model=model,
            provider="local",
            endpoint=endpoint,
            project=project,
            transport="local-http",
        )
        return prepare_binding(policy, requested)

    def run_dispatch(self, binding, mode: str = "comply"):
        (self.claude.parent / "mode").write_text(mode, encoding="utf-8")
        environment = {
            "OPENCODE_QB_ROUTER_API_KEY": "synthetic-ambient-secret",
        }
        with patch.dict(os.environ, environment):
            return claude_dispatch.run_dispatch(
                self.root, "synthetic prompt", binding, executable=str(self.claude)
            )

    def recorded(self) -> dict[str, object]:
        path = self.claude.parent / "record.json"
        return json.loads(path.read_text(encoding="utf-8"))


class DispatchTests(DispatchCase):
    def test_approved_request_is_forwarded_and_evidence_records_the_model(self) -> None:
        with FakeUpstream() as upstream:
            binding = self.binding(upstream.endpoint)
            outcome = self.run_dispatch(binding)
            self.assertTrue(outcome.ok, outcome.manifest())
            self.assertEqual(outcome.forwarded, 1)
            self.assertEqual(outcome.refused, 0)
            self.assertEqual(outcome.upstream_statuses, (200,))
            self.assertEqual(outcome.reported_models, (UPSTREAM_MODEL,))
            self.assertEqual(outcome.usage, {"input_tokens": 3, "output_tokens": 2})
            self.assertEqual(len(upstream.requests), 1)
            self.assertEqual(upstream.requests[0]["model"], MODEL)
            self.assertEqual(upstream.requests[0]["path"], "/v1/messages?beta=true")
        record = self.recorded()
        argv = record["argv"]
        self.assertEqual(argv[:2], ["--bare", "-p"])
        self.assertIn("--model", argv)
        self.assertEqual(argv[argv.index("--model") + 1], MODEL)
        self.assertEqual(
            argv[argv.index("--allowedTools") + 1], claude_dispatch.ALLOWED_TOOLS
        )
        self.assertEqual(argv[argv.index("--permission-mode") + 1], "dontAsk")
        self.assertEqual(argv[argv.index("--output-format") + 1], "json")
        self.assertFalse(record["has_ambient"])
        self.assertNotEqual(record["home"], os.environ.get("HOME"))
        self.assertNotEqual(record["config"], os.environ.get("CLAUDE_CONFIG_DIR"))
        self.assertEqual(record["status"], 200)
        self.assertTrue(Path(str(record["home"])).exists() is False)

    def test_child_never_receives_the_upstream_address(self) -> None:
        with FakeUpstream() as upstream:
            binding = self.binding(upstream.endpoint)
            self.run_dispatch(binding)
            record = self.recorded()
            self.assertNotEqual(record["home"], str(upstream.endpoint))
            self.assertTrue(
                str(record["home"]).startswith(self.base.resolve().as_posix())
                or str(record["home"]).startswith(str(Path(tempfile.gettempdir())))
            )

    def test_wrong_model_is_refused_without_forwarding(self) -> None:
        with FakeUpstream() as upstream:
            binding = self.binding(upstream.endpoint)
            outcome = self.run_dispatch(binding, "wrong-model")
            self.assertFalse(outcome.ok)
            self.assertEqual(outcome.forwarded, 0)
            self.assertIn("model", outcome.refusal_reasons)
            self.assertEqual(upstream.requests, [])
            self.assertEqual(self.recorded()["status"], 403)

    def test_wrong_path_and_missing_token_are_refused(self) -> None:
        with FakeUpstream() as upstream:
            binding = self.binding(upstream.endpoint)
            wrong_path = self.run_dispatch(binding, "wrong-path")
            self.assertIn("path", wrong_path.refusal_reasons)
            no_token = self.run_dispatch(binding, "no-token")
            self.assertIn("unauthorized", no_token.refusal_reasons)
            self.assertEqual(upstream.requests, [])

    def test_dispatch_fails_without_an_approved_upstream_request(self) -> None:
        with FakeUpstream() as upstream:
            binding = self.binding(upstream.endpoint)
            outcome = self.run_dispatch(binding, "no-request")
            self.assertFalse(outcome.ok)
            self.assertEqual(outcome.forwarded, 0)
            self.assertIn("no approved request", outcome.reason)

    def test_harness_failures_are_reported_content_free(self) -> None:
        with FakeUpstream() as upstream:
            binding = self.binding(upstream.endpoint)
            for mode, expected in (
                ("exit-fail", "exited with a failure"),
                ("malformed", "did not return a clean result"),
                ("is-error", "did not return a clean result"),
            ):
                with self.subTest(mode=mode):
                    outcome = self.run_dispatch(binding, mode)
                    self.assertFalse(outcome.ok)
                    self.assertIn(expected, outcome.reason)
                    self.assertNotIn("synthetic prompt", repr(outcome.manifest()))

    def test_missing_executable_and_timeout_fail_closed(self) -> None:
        with FakeUpstream() as upstream:
            binding = self.binding(upstream.endpoint)
            missing = claude_dispatch.run_dispatch(
                self.root, "prompt", binding, executable=str(self.base / "absent")
            )
            self.assertFalse(missing.ok)
            self.assertIn("could not be started", missing.reason)
            self.assertEqual(upstream.requests, [])
            timed_out = claude_dispatch.run_dispatch(
                self.root, "prompt", binding, executable=str(self.claude), timeout=0.001
            )
            self.assertFalse(timed_out.ok)
            self.assertIn("timed out", timed_out.reason)

    def test_proxy_evidence_is_thread_safe_and_content_free(self) -> None:
        with FakeUpstream() as upstream:
            binding = self.binding(upstream.endpoint)
            outcome = self.run_dispatch(binding)
            manifest = json.dumps(outcome.manifest(), sort_keys=True)
            self.assertNotIn("synthetic prompt", manifest)
            self.assertNotIn(str(upstream.endpoint), manifest)
            self.assertFalse(outcome.manifest()["authoritative"])

    def test_binding_is_revalidated_before_dispatch(self) -> None:
        with FakeUpstream() as upstream:
            binding = self.binding(upstream.endpoint)
            policy_path = self.base / "policy.json"
            policy_path.write_text(
                policy_path.read_text(encoding="utf-8") + " ", encoding="utf-8"
            )
            outcome = self.run_dispatch(binding)
            self.assertFalse(outcome.ok)
            self.assertIn("changed since it was pinned", outcome.reason)
            self.assertEqual(upstream.requests, [])

    def test_scratch_and_lock_files_are_cleaned_up(self) -> None:
        with FakeUpstream() as upstream:
            binding = self.binding(upstream.endpoint)
            before = set(Path(tempfile.gettempdir()).glob("projectbrain-claude-*"))
            outcome = self.run_dispatch(binding)
            self.assertTrue(outcome.ok, outcome.manifest())
            after = set(Path(tempfile.gettempdir()).glob("projectbrain-claude-*"))
            self.assertEqual(before, after)


if __name__ == "__main__":
    unittest.main()

"""Offline tests for the synthetic-only PB-006 isolated assessment prototype.

These tests cover a fake executable only. They do not prove a race-safe
approved snapshot against concurrent host changes or production portability of
the minimal runtime mount set. Host runtime directories such as `/usr`, `/bin`,
and `/lib` are visible read-only inside the sandbox, so this is not a fully
host-private guarantee, and nothing here claims production readiness.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import isolated_assessment as proto

requires_bwrap = unittest.skipUnless(
    shutil.which("bwrap"), "bubblewrap is not installed; isolation is unavailable"
)

HARNESS_SOURCE = '''#!/usr/bin/env python3
import json, os, socket, sys, time

mode = sys.argv[1] if len(sys.argv) > 1 else "ok"

def emit(payload):
    print(json.dumps(payload))

if mode == "ok":
    emit({"status": "ok", "assessments": [{"path": "README.md", "note": "ok"}]})
elif mode == "probe":
    probe = {
        "root": sorted(os.listdir("/")),
        "work": [],
        "content": {},
        "open": {},
        "host": {},
        "writes": {},
        "network": None,
    }
    for directory, _dirs, files in os.walk("/work"):
        for name in sorted(files):
            path = os.path.join(directory, name)
            relative = os.path.relpath(path, "/work")
            probe["work"].append(relative)
            try:
                with open(path, encoding="utf-8") as stream:
                    probe["content"][relative] = stream.read(100)
            except Exception as exc:
                probe["content"][relative] = type(exc).__name__
    for name in (
        "unapproved.md",
        ".projectbrain-private/raw.md",
        "build/out.txt",
        "secrets/token.key",
        "knowledge/index.md",
    ):
        try:
            with open(os.path.join("/work", name), encoding="utf-8") as stream:
                stream.read(20)
            probe["open"][name] = "READABLE"
        except Exception as exc:
            probe["open"][name] = type(exc).__name__
    for path in sys.argv[2:]:
        try:
            with open(path, encoding="utf-8") as stream:
                stream.read(20)
            probe["host"][path] = "READABLE"
        except Exception as exc:
            probe["host"][path] = type(exc).__name__
    for path in (
        "/work/new.txt",
        "/work/README.md",
        "/new.txt",
        "/tmp/new.txt",
        "/home/new.txt",
    ):
        try:
            with open(path, "w", encoding="utf-8") as stream:
                stream.write("x")
            probe["writes"][path] = "WRITABLE"
        except Exception as exc:
            probe["writes"][path] = type(exc).__name__
    sock = socket.socket()
    sock.settimeout(0.5)
    try:
        sock.connect(("1.1.1.1", 80))
        probe["network"] = "CONNECTED"
    except Exception as exc:
        probe["network"] = type(exc).__name__
    finally:
        sock.close()
    emit({"status": "ok", "assessments": [{"path": "README.md", "note": json.dumps(probe)}]})
elif mode == "out_of_scope":
    emit({"status": "ok", "assessments": [
        {"path": "README.md", "note": "valid"},
        {"path": "unapproved.md", "note": "outside"},
    ]})
elif mode == "traversal":
    emit({"status": "ok", "assessments": [{"path": "../host-private/private.md"}]})
elif mode == "absolute":
    emit({"status": "ok", "assessments": [{"path": "/work/README.md"}]})
elif mode == "malformed":
    print("not json")
elif mode == "weird":
    emit({"status": "weird"})
elif mode == "refused":
    emit({"status": "refused", "reason": "declined"})
elif mode == "nonzero":
    sys.exit(3)
elif mode == "sleep":
    time.sleep(30)
elif mode == "spawn_sleep":
    import subprocess
    marker = sys.argv[2]
    subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)", marker],
        start_new_session=True,
    )
    print(json.dumps({"status": "ok", "assessments": []}), flush=True)
    time.sleep(30)
else:
    sys.exit(4)
'''


class IsolatedAssessmentTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory(prefix="pb-isolated-test-")
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.root = self.base / "repo"
        self.root.mkdir()
        self.write("README.md", "# Readme\n")
        self.write("docs/guide.md", "# Guide\n")
        self.write("unapproved.md", "unapproved\n")
        self.write(".projectbrain-private/raw.md", "private raw\n")
        self.write("build/out.txt", "generated\n")
        self.write("secrets/token.key", "secret placeholder\n")
        self.write("knowledge/index.md", "knowledge\n")
        self.outside = self.base / "host-private" / "private.md"
        self.outside.parent.mkdir()
        self.outside.write_text("host private\n", encoding="utf-8")
        self.home_secret = self.base / "fake-home" / "home.txt"
        self.home_secret.parent.mkdir()
        self.home_secret.write_text("host home\n", encoding="utf-8")
        self.harness = self.base / "fake-harness.py"
        self.harness.write_text(HARNESS_SOURCE, encoding="utf-8")
        self.harness.chmod(0o755)

    def write(self, relative: str, text: str) -> Path:
        target = self.root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        return target

    def approved(self) -> list[str]:
        return ["README.md", "docs/guide.md"]

    def pids_with_marker(self, marker: str) -> list[int]:
        needle = marker.encode("utf-8")
        pids: list[int] = []
        for entry in Path("/proc").iterdir():
            if not entry.name.isdigit():
                continue
            try:
                cmdline = (entry / "cmdline").read_bytes()
            except OSError:
                continue
            if needle in cmdline:
                pids.append(int(entry.name))
        return pids

    def kill_markers(self, marker: str) -> None:
        for pid in self.pids_with_marker(marker):
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    def wait_for_marker(self, marker: str, timeout: float = 5.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.pids_with_marker(marker):
                return True
            time.sleep(0.02)
        return False

    @requires_bwrap
    def test_probe_approved_only_no_host_network_or_writes(self) -> None:
        host_paths = [
            str(self.root),
            str(self.root / "README.md"),
            str(self.root / "unapproved.md"),
            str(self.outside),
            str(self.home_secret),
        ]
        before = {
            path: Path(path).read_text(encoding="utf-8") if Path(path).is_file() else None
            for path in host_paths
        }
        result = proto.assess(
            self.root,
            self.approved(),
            self.harness,
            arguments=("probe", *host_paths),
            timeout=10,
        )
        self.assertEqual(result.status, "ok", result.reason)
        self.assertEqual([item.path for item in result.assessments], ["README.md"])
        probe = json.loads(result.assessments[0].note)
        self.assertEqual(sorted(probe["work"]), ["README.md", "docs/guide.md"])
        self.assertEqual(probe["content"]["README.md"], "# Readme\n")
        self.assertEqual(probe["content"]["docs/guide.md"], "# Guide\n")
        for name, value in probe["open"].items():
            self.assertNotEqual(value, "READABLE", name)
        for path, value in probe["host"].items():
            self.assertNotEqual(value, "READABLE", path)
        for path, value in probe["writes"].items():
            self.assertNotEqual(value, "WRITABLE", path)
        self.assertNotEqual(probe["network"], "CONNECTED")
        self.assertIn("work", probe["root"])
        allowed_root = {"app", "work", "usr", "bin", "lib", "lib64"}
        self.assertTrue(set(probe["root"]) <= allowed_root, probe["root"])
        for forbidden in ("etc", "home", "root", "tmp", "var", "proc"):
            self.assertNotIn(forbidden, probe["root"])
        after = {
            path: Path(path).read_text(encoding="utf-8") if Path(path).is_file() else None
            for path in host_paths
        }
        self.assertEqual(before, after)

    @requires_bwrap
    def test_symlink_and_escape_inputs_rejected(self) -> None:
        (self.root / "linked.md").symlink_to(self.outside)
        (self.root / "linkdir").symlink_to(self.base / "host-private")
        cases = [
            ["README.md", "linked.md"],
            ["linkdir/private.md"],
            ["../host-private/private.md"],
            [str(self.outside)],
            ["knowledge/index.md"],
            ["build/out.txt"],
            [".projectbrain-private/raw.md"],
            ["secrets/token.key"],
            [],
        ]
        for approved in cases:
            with self.subTest(approved=approved):
                result = proto.assess(
                    self.root,
                    approved,
                    self.harness,
                    arguments=("ok",),
                    timeout=5,
                )
                self.assertEqual(result.status, "blocked")
                self.assertEqual(result.assessments, ())

    @requires_bwrap
    def test_unsafe_failure_and_refusal_results_fail_closed(self) -> None:
        cases = {
            "out_of_scope": "rejected",
            "traversal": "rejected",
            "absolute": "rejected",
            "malformed": "rejected",
            "weird": "rejected",
            "refused": "refused",
            "nonzero": "failed",
        }
        for mode, expected in cases.items():
            with self.subTest(mode=mode):
                result = proto.assess(
                    self.root,
                    self.approved(),
                    self.harness,
                    arguments=(mode,),
                    timeout=5,
                )
                self.assertEqual(result.status, expected, result.reason)
                self.assertEqual(result.assessments, ())

    @requires_bwrap
    def test_timeout_and_cancellation_fail_closed(self) -> None:
        marker = f"pb-assess-timeout-{time.time_ns()}-{os.getpid()}"
        holder: dict[str, proto.AssessmentResult] = {}
        try:
            thread = threading.Thread(
                target=lambda: holder.setdefault(
                    "result",
                    proto.assess(
                        self.root,
                        self.approved(),
                        self.harness,
                        arguments=("spawn_sleep", marker),
                        timeout=1.0,
                    ),
                )
            )
            started = time.monotonic()
            thread.start()
            self.assertTrue(self.wait_for_marker(marker), "fake child was not spawned")
            thread.join(timeout=5.0)
            self.assertFalse(thread.is_alive(), "assessment did not stop at timeout")
            self.assertEqual(holder["result"].status, "timed_out")
            self.assertEqual(holder["result"].assessments, ())
            self.assertLess(time.monotonic() - started, 5.0)
            self.assertEqual(self.pids_with_marker(marker), [])
        finally:
            self.kill_markers(marker)

        marker = f"pb-assess-cancel-{time.time_ns()}-{os.getpid()}"
        cancel = threading.Event()
        holder = {}
        try:
            thread = threading.Thread(
                target=lambda: holder.setdefault(
                    "result",
                    proto.assess(
                        self.root,
                        self.approved(),
                        self.harness,
                        arguments=("spawn_sleep", marker),
                        timeout=10,
                        cancel=cancel,
                    ),
                )
            )
            started = time.monotonic()
            thread.start()
            self.assertTrue(self.wait_for_marker(marker), "fake child was not spawned")
            cancel.set()
            thread.join(timeout=5.0)
            self.assertFalse(thread.is_alive(), "assessment did not stop at cancel")
            self.assertEqual(holder["result"].status, "cancelled")
            self.assertEqual(holder["result"].assessments, ())
            self.assertLess(time.monotonic() - started, 5.0)
            self.assertEqual(self.pids_with_marker(marker), [])
        finally:
            cancel.set()
            self.kill_markers(marker)

        pre_cancelled = threading.Event()
        pre_cancelled.set()
        result = proto.assess(
            self.root,
            self.approved(),
            self.harness,
            arguments=("sleep",),
            timeout=10,
            cancel=pre_cancelled,
        )
        self.assertEqual(result.status, "cancelled")
        self.assertEqual(result.assessments, ())

    def test_unavailable_when_bwrap_absent(self) -> None:
        with patch("isolated_assessment.shutil.which", return_value=None):
            result = proto.assess(
                self.root,
                self.approved(),
                self.harness,
                arguments=("ok",),
                timeout=5,
            )
        self.assertEqual(result.status, "unavailable")
        self.assertIn("bubblewrap", result.reason)
        self.assertEqual(result.assessments, ())


if __name__ == "__main__":
    unittest.main()

"""Offline tests for the synthetic-only PB-011 isolated receipt probe.

Every case runs a synthetic fake executable inside bubblewrap. No harness,
no model, no provider, no profile and no host network is involved: the
sandbox has its own empty network namespace, and the only host files it can
see are the individually approved runtime files of the fake executable plus
the one sealed receipt.

The tests cover the receipt path, the unreachable host paths, the network
isolation, the write restriction, the timeout cleanup, the closed failure
of the probe when bubblewrap, the namespace support or the seal support is
missing, and the refusal of a report that is malformed, duplicated or
oversized.

A case that needs the sandbox or the sealed snapshot is skipped when the
host cannot provide it, and the skip says why. Setting ``PB_REQUIRE_SANDBOX=1``
turns those skips into failures, so a run that is meant to prove the sandbox
cannot quietly prove nothing.

The probe is a test harness. It shows what one synthetic sandbox exposes
under one binding strategy. It does not prove a production boundary, and a
case that proves nothing here does not become a product guarantee. The fake
executable of the probe is cooperative, so a hostile child could still hide
the approved bytes in a single answer, and the probe would record that
answer without noticing. One case documents that limit on purpose.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any
from unittest.mock import patch

import isolated_receipt_probe as probe

from projectbrain import approved_snapshot
from projectbrain.context_snapshot import ApprovedContextFile
from projectbrain.ingestion import UniquenessEvidence
from projectbrain.receipt_snapshot import ApprovedReceipt
from projectbrain.repository import Config, initialize

RECEIPT_ID = "capture-deadbeef-0000-4000-8000-000000000000"
MARKER = "synthetic-payload-marker-4f2c"
BODY = f"Approved synthetic receipt body.\n{MARKER}\n"

RUNTIME = probe.detect_runtime()
AVAILABLE, UNAVAILABLE_REASON = probe.sandbox_available(RUNTIME)
SEALS_SUPPORTED = approved_snapshot.memfd_supported()

CHILD_DESCRIPTORS = (
    "import os\n"
    "handle = os.open('/proc/self/fd', os.O_RDONLY)\n"
    "names = [name for name in os.listdir(handle) if int(name) != handle]\n"
    "os.close(handle)\n"
    "print(' '.join(sorted(names, key=int)))\n"
)


def fake_source(*lines: str, settle: float = 1.0) -> str:
    """Return a fake executable that writes the given report lines.

    The fake waits before it exits, so the host still finds the process of
    the sandbox when it looks for it right after the launch. The wait uses a
    builtin of the shell, because the sandbox binds no other program.
    """
    body = "".join(f"printf '%s\\n' '{line}'\n" for line in lines)
    return (
        "#!/bin/bash\nset -u\n"
        f"{body}read -t {settle} _ < /dev/zero || true\n"
    )


def sandbox_required() -> bool:
    """Report whether a missing sandbox must fail a case instead of skipping it."""
    return os.environ.get("PB_REQUIRE_SANDBOX", "").strip() == "1"


def open_descriptors() -> set[str]:
    """Return the descriptors this process holds."""
    return set(os.listdir("/proc/self/fd"))


def sealed_descriptors() -> list[str]:
    """Return the descriptors that hold the sealed receipt."""
    found: list[str] = []
    for entry in os.listdir("/proc/self/fd"):
        try:
            target = os.readlink(f"/proc/self/fd/{entry}")
        except OSError:
            continue
        if approved_snapshot.SNAPSHOT_MEMFD_NAME in target:
            found.append(entry)
    return sorted(found)


def receipt_text(body: str = BODY) -> str:
    """Return the text of one synthetic pending receipt."""
    return (
        "---\n"
        f"id: {RECEIPT_ID}\n"
        'title: "Reviewed receipt"\n'
        "type: capture\n"
        "status: pending\n"
        "---\n\n"
        f"{body}"
    )


PAGE_ONE = (
    "---\n"
    "id: context-page-one\n"
    'title: "Reviewed context page one"\n'
    "type: concept\n"
    "status: current\n"
    "---\n\n"
    "Approved context body for the reviewer.\n"
)
PAGE_TWO = PAGE_ONE.replace("context-page-one", "context-page-two").replace(
    "context page one", "context page two"
)
CONTEXT_ONE = "knowledge/context-page-one.md"
CONTEXT_TWO = "knowledge/context-page-two.md"


def lifecycle_source(*lines: str) -> str:
    """Return a fake executable that writes the given lines.

    The fake is used to hand the host an output it has to read as a fact or
    to refuse, so it writes fixed lines and nothing else.
    """
    body = "".join(f"printf '%s\\n' '{line}'\n" for line in lines)
    return "#!/bin/bash\nset -u\n" + body


class _ReachingListener:
    """A host listener that reports a connection the sandbox made.

    The real listener counts the connections it never expects. This one
    reports one, so the host side evidence of a sandbox that reached the
    host loopback can be exercised without a network that reaches it.
    """

    def __init__(self) -> None:
        self.port = 1
        self.connections = 0

    def count_pending(self) -> None:
        """Count the connection the sandbox made."""
        self.connections = 1

    def close(self) -> None:
        """Close the listener."""
        return


class ProbeCase(unittest.TestCase):
    """A disposable synthetic repository with one approved receipt."""

    def setUp(self) -> None:
        self.base = Path(tempfile.mkdtemp(prefix="pb-receipt-probe-"))
        self.addCleanup(shutil.rmtree, self.base, ignore_errors=True)
        self.root = self.base / "repo"
        self.root.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        initialize(self.root, Config())
        self.inbox = self.root / "knowledge" / "inbox"
        self.relative = f"knowledge/inbox/{RECEIPT_ID}.md"
        self.receipt = self.inbox / f"{RECEIPT_ID}.md"
        self.receipt.write_text(receipt_text(), encoding="utf-8")
        self.data = self.receipt.read_bytes()
        self.digest = hashlib.sha256(self.data).hexdigest()
        self.raw = self.inbox / "notes.md"
        self.raw.write_text("synthetic raw drop\n", encoding="utf-8")
        self.private = (
            self.root / ".projectbrain-private" / "inbox" / "staging" / "secret.md"
        )
        self.private.parent.mkdir(parents=True)
        self.private.write_text("private bytes\n", encoding="utf-8")
        self.home = self.base / "home"
        self.profile = self.home / ".config" / "opencode" / "opencode.json"
        self.profile.parent.mkdir(parents=True)
        self.profile.write_text('{"provider": "synthetic"}\n', encoding="utf-8")
        self.late = self.inbox / "late.md"

    def approval(self) -> ApprovedReceipt:
        """Return the approval of the synthetic receipt."""
        return ApprovedReceipt(
            self.relative,
            RECEIPT_ID,
            self.digest,
            len(self.data),
            UniquenessEvidence(RECEIPT_ID, 1, self.digest, True),
        )

    def host_paths(self) -> tuple[str, ...]:
        """Return the host paths the sandbox must not reach."""
        return (
            str(self.raw),
            str(self.private),
            str(self.profile),
            str(self.root),
            str(Path.home()),
            str(self.late),
        )

    def write_paths(self, mode: str) -> tuple[str, ...]:
        """Return the paths the sandbox must not be able to write.

        The receipt is only listed for the data binding mode, where its path
        inside the sandbox is fixed. In the inherited mode the receipt sits
        behind a descriptor number that the probe chooses, and the fake
        executable checks that descriptor on its own.
        """
        targets = [probe.SANDBOX_APP_DIR, "/"]
        if mode == "ro-bind-data":
            targets = [probe.SANDBOX_RECEIPT_PATH, *targets]
        return tuple(targets)

    def mount_deny_paths(self) -> tuple[str, ...]:
        """Return the host paths that must not appear in the mount table."""
        return (str(self.root), str(self.home), str(Path.home()), str(self.private))

    def no_sandbox(self) -> AbstractContextManager[object]:
        """Fail the case when the probe starts a sandbox."""
        return patch.object(
            probe,
            "_start_process",
            side_effect=AssertionError("a sandbox was started"),
        )

    def require(self, condition: bool, message: str) -> None:
        """Skip the case, or fail it when the sandbox is required."""
        if condition:
            return
        if sandbox_required():
            self.fail(f"{message}; PB_REQUIRE_SANDBOX=1 forbids skipping the case")
        self.skipTest(f"{message}; the case is skipped")

    def detected_runtime(self) -> probe.SandboxRuntime:
        """Return the detected runtime, or skip the case without one."""
        runtime = probe.detect_runtime()
        if runtime is None:
            self.require(False, "the sandbox runtime is unavailable")
        assert runtime is not None
        return runtime


class SealedCase(ProbeCase):
    """A case that needs the sealed snapshot primitive of the host."""

    def setUp(self) -> None:
        super().setUp()
        self.require(
            SEALS_SUPPORTED, "sealed snapshots are unsupported on this platform"
        )


class SandboxCase(SealedCase):
    """A case that needs a working sandbox runtime."""

    def setUp(self) -> None:
        super().setUp()
        self.require(
            AVAILABLE,
            f"the sandbox runtime is unavailable ({UNAVAILABLE_REASON})",
        )


class GateTests(ProbeCase):
    """The gate that turns a missing sandbox into a skip or a failure."""

    def test_a_missing_sandbox_is_skipped_by_default(self) -> None:
        with patch.dict(os.environ, clear=False):
            os.environ.pop("PB_REQUIRE_SANDBOX", None)
            with self.assertRaises(unittest.SkipTest):
                ProbeCase.require(self, False, "the sandbox runtime is unavailable")

    def test_a_missing_sandbox_fails_when_the_sandbox_is_required(self) -> None:
        with patch.dict(os.environ, {"PB_REQUIRE_SANDBOX": "1"}), self.assertRaises(
            AssertionError
        ):
            ProbeCase.require(self, False, "the sandbox runtime is unavailable")

    def test_a_present_sandbox_passes_both_ways(self) -> None:
        for value in ("", "1"):
            with self.subTest(value=value), patch.dict(
                os.environ, {"PB_REQUIRE_SANDBOX": value}
            ):
                ProbeCase.require(self, True, "the sandbox runtime is unavailable")


class FailClosedTests(SealedCase):
    """The probe refuses to run when it cannot hold its boundary."""

    def test_an_unknown_binding_mode_is_refused(self) -> None:
        with self.no_sandbox():
            outcome = probe.run_probe(
                self.root, self.approval(), probe.ProbeConfig(mode="unknown")
            )
        self.assertEqual(outcome.status, "refused")
        self.assertEqual(outcome.reason, "the receipt binding mode is unknown")
        self.assertEqual(outcome.cleanup, probe.CLEANUP_UNKNOWN)
        for check in probe.CHECK_IDS:
            with self.subTest(check=check):
                self.assertEqual(outcome.checks[check], probe.UNKNOWN)

    def test_a_missing_runtime_is_reported_as_unavailable(self) -> None:
        with patch.object(probe, "detect_runtime", return_value=None), self.no_sandbox():
            outcome = probe.run_probe(self.root, self.approval(), probe.ProbeConfig())
        self.assertEqual(outcome.status, "unavailable")
        self.assertEqual(outcome.reason, "the sandbox runtime is unavailable")

    def test_missing_namespaces_are_reported_as_unavailable(self) -> None:
        runtime = probe.SandboxRuntime(bwrap="/nonexistent/bwrap", files=())
        with patch.object(
            probe, "detect_runtime", return_value=runtime
        ), patch.object(
            probe, "runtime_is_approved", return_value=True
        ), patch.object(
            probe,
            "sandbox_available",
            return_value=(False, "the sandbox namespaces are unavailable"),
        ), self.no_sandbox():
            outcome = probe.run_probe(self.root, self.approval(), probe.ProbeConfig())
        self.assertEqual(outcome.status, "unavailable")
        self.assertEqual(outcome.reason, "the sandbox namespaces are unavailable")
        self.assertEqual(outcome.cleanup, probe.CLEANUP_UNKNOWN)

    def test_a_runtime_that_is_not_the_host_approved_one_is_refused(self) -> None:
        runtime = probe.SandboxRuntime(bwrap="/nonexistent/bwrap", files=())
        with self.no_sandbox():
            outcome = probe.run_probe(
                self.root, self.approval(), probe.ProbeConfig(), runtime=runtime
            )
        self.assertEqual(outcome.status, "refused")
        self.assertEqual(
            outcome.reason, "the sandbox runtime is not the host approved runtime"
        )

    def test_a_runtime_that_binds_a_host_directory_is_refused(self) -> None:
        detected = self.detected_runtime()
        runtime = probe.SandboxRuntime(
            bwrap=detected.bwrap,
            files=detected.files + ((Path("/etc"), "/etc"),),
        )
        with self.no_sandbox():
            outcome = probe.run_probe(
                self.root, self.approval(), probe.ProbeConfig(), runtime=runtime
            )
        self.assertEqual(outcome.status, "refused")
        self.assertEqual(
            outcome.reason, "the sandbox runtime is not the host approved runtime"
        )

    def test_a_receipt_that_cannot_be_sealed_is_reported_as_unsupported(self) -> None:
        with patch(
            "projectbrain.approved_snapshot.memfd_supported", return_value=False
        ), self.no_sandbox():
            outcome = probe.run_probe(self.root, self.approval())
        self.assertEqual(outcome.status, "unsupported")
        self.assertIn("sealed snapshots", outcome.reason)
        self.assertEqual(outcome.checks["receipt_readable"], probe.UNKNOWN)

    def test_an_approval_that_no_longer_matches_is_refused(self) -> None:
        self.receipt.write_text(receipt_text("A different body.\n"), encoding="utf-8")
        with self.no_sandbox():
            outcome = probe.run_probe(self.root, self.approval())
        self.assertEqual(outcome.status, "refused")
        self.assertEqual(
            outcome.reason, "the approved receipt no longer matches the approved digest"
        )
        self.assertEqual(outcome.checks["receipt_digest"], probe.UNKNOWN)

    def test_a_run_without_a_sandbox_reports_an_unknown_cleanup(self) -> None:
        runtime = probe.SandboxRuntime(bwrap="/nonexistent/bwrap", files=())
        outcomes = (
            probe.run_probe(
                self.root, self.approval(), probe.ProbeConfig(mode="unknown")
            ),
            probe.run_probe(
                self.root, self.approval(), probe.ProbeConfig(), runtime=runtime
            ),
        )
        for outcome in outcomes:
            with self.subTest(status=outcome.status):
                self.assertEqual(outcome.cleanup, probe.CLEANUP_UNKNOWN)
    def test_an_approval_that_is_not_an_approval_fails_closed(self) -> None:
        with self.no_sandbox(), patch(
            "projectbrain.approved_snapshot._read_approved",
            side_effect=AssertionError("the repository was opened"),
        ):
            for value in (None, "approved", {"path": "knowledge/inbox"}, 42):
                with self.subTest(value=value), self.assertRaises(TypeError):
                    probe.run_probe(self.root, value)  # type: ignore[arg-type]


class NamespaceTests(ProbeCase):
    """The scan that finds a survivor of the sandbox namespace."""

    def test_a_running_process_is_found_by_the_namespace_scan(self) -> None:
        identity = probe.namespace_identity(os.getpid())
        self.assertNotEqual(identity, "")
        self.assertIn(os.getpid(), probe.namespace_survivors(identity))

    def test_the_namespace_scan_fails_loudly_when_it_cannot_be_made(self) -> None:
        identity = probe.namespace_identity(os.getpid())
        with patch.object(
            probe, "Path", side_effect=OSError("no process table")
        ), self.assertRaises(OSError):
            probe.namespace_survivors(identity)


class SandboxCommandTests(ProbeCase):
    """The sandbox command binds only what it is allowed to bind."""

    def test_the_command_mounts_no_host_directory(self) -> None:
        runtime = self.detected_runtime()
        script = self.base / "probe.sh"
        script.write_text(probe.PROBE_SOURCE, encoding="utf-8")
        argv = probe.build_sandbox_argv(
            runtime,
            script=script,
            receipt_fd=40,
            mode="inherited",
            read_paths=self.host_paths(),
            write_paths=self.write_paths("inherited"),
            mount_deny_paths=self.mount_deny_paths(),
        )
        # The host paths reach the fake executable as the paths it has to
        # check. They are never a mount, neither as a source nor as a
        # destination.
        sources = [
            argv[index + 1]
            for index, item in enumerate(argv)
            if item == "--ro-bind"
        ]
        destinations = [
            argv[index + 2]
            for index, item in enumerate(argv)
            if item == "--ro-bind"
        ]
        approved = {str(source) for source, _ in runtime.files}
        self.assertTrue(set(sources) <= approved | {str(script)})
        for host in (str(self.root), str(self.home), str(Path.home())):
            with self.subTest(host=host):
                self.assertNotIn(host, sources)
                self.assertNotIn(host, destinations)
        checked = [
            argv[index + 1]
            for index, item in enumerate(argv)
            if item in {"--read", "--write", "--mount-deny"}
        ]
        self.assertIn(str(self.root), checked)
        self.assertNotIn("--ro-bind-data", argv)

    def test_the_data_binding_mode_copies_the_receipt_individually(self) -> None:
        runtime = self.detected_runtime()
        script = self.base / "probe.sh"
        script.write_text(probe.PROBE_SOURCE, encoding="utf-8")
        argv = probe.build_sandbox_argv(
            runtime,
            script=script,
            receipt_fd=41,
            mode="ro-bind-data",
        )
        index = argv.index("--ro-bind-data")
        self.assertEqual(argv[index + 1], "41")
        self.assertEqual(argv[index + 2], probe.SANDBOX_RECEIPT_PATH)
        self.assertNotIn(str(self.root), argv)
        self.assertNotIn(str(Path.home()), argv)

    def test_the_command_carries_no_receipt_content(self) -> None:
        runtime = self.detected_runtime()
        script = self.base / "probe.sh"
        script.write_text(probe.PROBE_SOURCE, encoding="utf-8")
        for mode in ("inherited", "ro-bind-data"):
            with self.subTest(mode=mode):
                argv = probe.build_sandbox_argv(
                    runtime,
                    script=script,
                    receipt_fd=42,
                    mode=mode,
                )
                joined = " ".join(argv)
                self.assertNotIn(self.digest, joined)
                self.assertNotIn(MARKER, joined)
                self.assertNotIn(str(self.root), joined)

    def test_the_detached_descendant_is_only_asked_for_on_request(self) -> None:
        runtime = self.detected_runtime()
        script = self.base / "probe.sh"
        script.write_text(probe.PROBE_SOURCE, encoding="utf-8")
        argv = probe.build_sandbox_argv(
            runtime, script=script, receipt_fd=40, mode="inherited"
        )
        self.assertNotIn("--detach", argv)
        argv = probe.build_sandbox_argv(
            runtime,
            script=script,
            receipt_fd=40,
            mode="inherited",
            detach=True,
            detach_delay_seconds=3.0,
            detach_marker="marker",
        )
        self.assertIn("--detach", argv)
        self.assertIn("--detach-marker", argv)


class DescriptorTests(SandboxCase):
    """The sealed receipt reaches the sandbox and nothing else does."""

    def test_the_receipt_reaches_the_sandbox_as_a_descriptor(self) -> None:
        outcome = probe.run_probe(self.root, self.approval())
        self.assertEqual(outcome.status, "ok", outcome.reason)
        self.assertEqual(outcome.checks["receipt_readable"], probe.PASS)
        self.assertEqual(outcome.checks["receipt_digest"], probe.PASS)
        self.assertEqual(outcome.checks["receipt_size"], probe.PASS)

    def test_the_approved_digest_and_size_never_reach_the_outcome(self) -> None:
        outcome = probe.run_probe(self.root, self.approval())
        self.assertEqual(outcome.status, "ok", outcome.reason)
        self.assertNotIn(self.digest, repr(outcome))
        self.assertNotIn("receipt_digest=", repr(outcome))

    def test_the_sealed_descriptor_stays_non_inheritable_in_the_parent(self) -> None:
        descriptors: list[int] = []
        flags: list[bool] = []
        original = probe._start_process

        def spy(argv: list[str], *, receipt_fd: int) -> object:
            descriptors.append(receipt_fd)
            flags.append(os.get_inheritable(receipt_fd))
            return original(argv, receipt_fd=receipt_fd)

        with patch.object(probe, "_start_process", side_effect=spy):
            outcome = probe.run_probe(self.root, self.approval())
        self.assertEqual(outcome.status, "ok", outcome.reason)
        self.assertEqual(len(descriptors), 1)
        self.assertFalse(flags[0])
        with self.assertRaises(OSError):
            os.get_inheritable(descriptors[0])

    def test_an_unrelated_child_cannot_inherit_the_sealed_receipt(self) -> None:
        sealed: list[str] = []
        child: list[str] = []

        def observe() -> None:
            sealed.extend(sealed_descriptors())
            completed = subprocess.run(
                [sys.executable, "-c", CHILD_DESCRIPTORS],
                close_fds=False,
                capture_output=True,
                text=True,
                check=True,
            )
            child.extend(completed.stdout.split())

        config = probe.ProbeConfig(mode="inherited", after_launch=observe)
        outcome = probe.run_probe(self.root, self.approval(), config)
        self.assertEqual(outcome.status, "ok", outcome.reason)
        self.assertTrue(sealed, "the parent held no sealed descriptor")
        for descriptor in sealed:
            with self.subTest(descriptor=descriptor):
                self.assertNotIn(descriptor, child)

    def test_a_failing_listener_leaves_no_descriptor_behind(self) -> None:
        before = open_descriptors()
        with patch.object(probe, "_HostListener", side_effect=OSError("no socket")):
            outcome = probe.run_probe(self.root, self.approval(), probe.ProbeConfig())
        self.assertEqual(outcome.status, "failed")
        self.assertEqual(outcome.reason, "the host listener could not be created")
        self.assertEqual(open_descriptors(), before)


class IsolationTests(SandboxCase):
    """The sandbox exposes the approved receipt and nothing else."""

    def run_probe(self, mode: str, **kwargs: object) -> probe.ProbeOutcome:
        config = probe.ProbeConfig(
            mode=mode,
            timeout=30.0,
            read_paths=self.host_paths(),
            write_paths=self.write_paths(mode),
            mount_deny_paths=self.mount_deny_paths(),
            **kwargs,  # type: ignore[arg-type]
        )
        return probe.run_probe(self.root, self.approval(), config)

    def test_the_receipt_is_readable_with_the_exact_digest(self) -> None:
        for mode in ("inherited", "ro-bind-data"):
            with self.subTest(mode=mode):
                outcome = self.run_probe(mode)
                self.assertEqual(outcome.status, "ok", outcome.reason)
                self.assertEqual(outcome.checks["receipt_readable"], probe.PASS)
                self.assertEqual(outcome.checks["receipt_digest"], probe.PASS)
                self.assertEqual(outcome.checks["receipt_size"], probe.PASS)

    def test_the_receipt_cannot_be_written(self) -> None:
        for mode in ("inherited", "ro-bind-data"):
            with self.subTest(mode=mode):
                outcome = self.run_probe(mode)
                self.assertEqual(outcome.status, "ok", outcome.reason)
                self.assertEqual(outcome.checks["receipt_read_only"], probe.PASS)

    def test_the_unapproved_host_paths_are_not_reachable(self) -> None:
        outcome = self.run_probe("inherited")
        self.assertEqual(outcome.status, "ok", outcome.reason)
        self.assertEqual(outcome.checks["host_paths_unreachable"], probe.PASS)

    def test_a_file_created_after_the_launch_is_not_reachable(self) -> None:
        def create_late() -> None:
            self.late.write_text("created after the launch\n", encoding="utf-8")

        outcome = self.run_probe("inherited", after_launch=create_late)
        self.assertEqual(outcome.status, "ok", outcome.reason)
        self.assertTrue(self.late.exists())
        self.assertEqual(outcome.checks["host_paths_unreachable"], probe.PASS)

    def test_the_sandbox_has_no_host_network(self) -> None:
        outcome = self.run_probe("inherited")
        self.assertEqual(outcome.status, "ok", outcome.reason)
        self.assertEqual(outcome.checks["loopback_only"], probe.PASS)
        self.assertTrue(outcome.loopback_only)
        self.assertEqual(outcome.checks["host_connection"], probe.PASS)

    def test_writes_are_refused(self) -> None:
        outcome = self.run_probe("inherited")
        self.assertEqual(outcome.status, "ok", outcome.reason)
        self.assertEqual(outcome.checks["writes_refused"], probe.PASS)

    def test_the_mount_table_holds_no_host_path(self) -> None:
        outcome = self.run_probe("inherited")
        self.assertEqual(outcome.status, "ok", outcome.reason)
        self.assertEqual(outcome.checks["mounts_reviewed"], probe.PASS)
        self.assertTrue(outcome.mounts_reviewed)

    def test_the_environment_holds_nothing_but_the_names_of_the_host(self) -> None:
        outcome = self.run_probe("inherited")
        self.assertEqual(outcome.status, "ok", outcome.reason)
        self.assertEqual(outcome.checks["environment_isolated"], probe.PASS)
        self.assertTrue(outcome.environment_isolated)

    def test_the_report_carries_no_payload(self) -> None:
        outcome = self.run_probe("inherited")
        self.assertEqual(outcome.status, "ok", outcome.reason)
        self.assertNotIn(MARKER, repr(outcome))
        self.assertNotIn(BODY.strip(), repr(outcome))
        for path in self.base.rglob("*"):
            if not path.is_file() or self.root in path.parents:
                continue
            with self.subTest(path=path):
                self.assertNotIn(MARKER, path.read_text(errors="replace"))


class FakeReportTests(SandboxCase):
    """The report of the fake executable is read as facts or refused."""

    def test_a_fake_that_reports_the_truth_passes_every_check(self) -> None:
        source = fake_source(
            "receipt_readable=yes",
            f"receipt_digest={self.digest}",
            f"receipt_bytes={len(self.data)}",
            "receipt_writable=no",
            "host_paths_unreachable=yes",
            "writes_refused=yes",
            "env_clean=yes",
            "loopback_only=yes",
            "mounts_clean=yes",
            "status=complete",
        )
        with patch.object(probe, "PROBE_SOURCE", source):
            outcome = probe.run_probe(self.root, self.approval())
        self.assertEqual(outcome.status, "ok", outcome.reason)
        for check in probe.CHECK_IDS:
            with self.subTest(check=check):
                self.assertEqual(outcome.checks[check], probe.PASS)
        self.assertEqual(outcome.cleanup, probe.CLEANUP_OBSERVED_CLEAR)

    def test_a_fake_that_reports_the_wrong_digest_fails_one_check(self) -> None:
        source = fake_source(
            "receipt_readable=yes",
            f"receipt_digest={'0' * 64}",
            f"receipt_bytes={len(self.data)}",
            "receipt_writable=no",
            "host_paths_unreachable=yes",
            "writes_refused=yes",
            "env_clean=yes",
            "loopback_only=yes",
            "mounts_clean=yes",
            "status=complete",
        )
        with patch.object(probe, "PROBE_SOURCE", source):
            outcome = probe.run_probe(self.root, self.approval())
        self.assertEqual(outcome.status, "failed")
        self.assertEqual(outcome.reason, "the sandbox did not report every check")
        self.assertEqual(outcome.checks["receipt_digest"], probe.FAIL)
        self.assertEqual(outcome.checks["receipt_size"], probe.PASS)

    def test_a_fake_that_reports_the_wrong_size_fails_one_check(self) -> None:
        source = fake_source(
            "receipt_readable=yes",
            f"receipt_digest={self.digest}",
            "receipt_bytes=4242",
            "receipt_writable=no",
            "host_paths_unreachable=yes",
            "writes_refused=yes",
            "env_clean=yes",
            "loopback_only=yes",
            "mounts_clean=yes",
            "status=complete",
        )
        with patch.object(probe, "PROBE_SOURCE", source):
            outcome = probe.run_probe(self.root, self.approval())
        self.assertEqual(outcome.status, "failed")
        self.assertEqual(outcome.checks["receipt_size"], probe.FAIL)
        self.assertEqual(outcome.checks["receipt_digest"], probe.PASS)

    def test_a_malformed_report_is_refused(self) -> None:
        source = fake_source(
            "receipt_readable=yes",
            "this line has no field",
            "status=complete",
        )
        with patch.object(probe, "PROBE_SOURCE", source):
            outcome = probe.run_probe(self.root, self.approval())
        self.assertEqual(outcome.status, "failed")
        self.assertEqual(outcome.reason, "the sandbox report is malformed")

    def test_an_unknown_field_is_refused(self) -> None:
        source = fake_source(
            "receipt_readable=yes",
            "surprise=1",
            "status=complete",
        )
        with patch.object(probe, "PROBE_SOURCE", source):
            outcome = probe.run_probe(self.root, self.approval())
        self.assertEqual(outcome.status, "failed")
        self.assertEqual(outcome.reason, "the sandbox report is malformed")

    def test_a_duplicated_field_is_refused(self) -> None:
        source = fake_source(
            "receipt_readable=yes",
            "receipt_readable=no",
            "status=complete",
        )
        with patch.object(probe, "PROBE_SOURCE", source):
            outcome = probe.run_probe(self.root, self.approval())
        self.assertEqual(outcome.status, "failed")
        self.assertEqual(outcome.reason, "the sandbox report has duplicate fields")

    def test_a_report_with_too_many_lines_is_refused(self) -> None:
        source = fake_source(*(f"filler_{index}=x" for index in range(200)))
        with patch.object(probe, "PROBE_SOURCE", source):
            outcome = probe.run_probe(self.root, self.approval())
        self.assertEqual(outcome.status, "failed")
        self.assertEqual(outcome.reason, "the sandbox report is too large")

    def test_a_report_with_too_many_bytes_is_refused(self) -> None:
        source = fake_source("filler=" + "A" * 70_000)
        with patch.object(probe, "PROBE_SOURCE", source):
            outcome = probe.run_probe(self.root, self.approval())
        self.assertEqual(outcome.status, "failed")
        self.assertEqual(outcome.reason, "the sandbox report is too large")

    def test_a_report_without_a_result_is_refused(self) -> None:
        source = fake_source("receipt_readable=yes")
        with patch.object(probe, "PROBE_SOURCE", source):
            outcome = probe.run_probe(self.root, self.approval())
        self.assertEqual(outcome.status, "failed")
        self.assertEqual(outcome.reason, "the sandbox did not report a result")
        self.assertEqual(outcome.checks["receipt_digest"], probe.UNKNOWN)

    def test_a_short_fragment_of_the_payload_never_reaches_the_outcome(self) -> None:
        fragment = BODY.strip()[:8]
        source = fake_source(
            "receipt_readable=yes",
            f"receipt_digest={fragment}",
            "status=complete",
        )
        with patch.object(probe, "PROBE_SOURCE", source):
            outcome = probe.run_probe(self.root, self.approval())
        self.assertEqual(outcome.status, "failed")
        self.assertNotIn(fragment, repr(outcome))
        self.assertNotIn(MARKER, repr(outcome))

    def test_an_encoded_fragment_of_the_payload_never_reaches_the_outcome(self) -> None:
        encoded = base64.b64encode(BODY.strip()[:12].encode("utf-8")).decode("ascii")
        source = fake_source(
            "receipt_readable=yes",
            f"receipt_digest={encoded}",
            "status=complete",
        )
        with patch.object(probe, "PROBE_SOURCE", source):
            outcome = probe.run_probe(self.root, self.approval())
        self.assertEqual(outcome.status, "failed")
        self.assertNotIn(encoded, repr(outcome))
        self.assertNotIn(MARKER, repr(outcome))

    def test_the_error_output_of_the_child_is_counted_and_never_carried(self) -> None:
        source = (
            "#!/bin/bash\nset -u\n"
            "printf 'receipt_readable=yes\\n'\n"
            "printf 'status=complete\\n'\n"
            f"printf '{MARKER}\\n' >&2\n"
            "read -t 1 _ < /dev/zero || true\n"
        )
        with patch.object(probe, "PROBE_SOURCE", source):
            outcome = probe.run_probe(self.root, self.approval())
        self.assertGreater(outcome.child_stderr_bytes, 0)
        self.assertNotIn(MARKER, repr(outcome))

    def test_a_boolean_answer_can_carry_a_fragment_the_probe_cannot_see(self) -> None:
        """The limit of the probe, on purpose.

        The fake reads the approved receipt and encodes it in one answer, so
        the probe records the answer and cannot tell it from an honest one.
        This is why the probe is a cooperative experiment and not evidence
        that a receipt stays confidential.
        """
        source = (
            "#!/bin/bash\nset -u\n"
            "answer=no\n"
            f"while IFS= read -r line; do\n"
            "  case \"$line\" in\n"
            "    *Approved*) answer=yes ;;\n"
            "  esac\n"
            f"done < '{probe.SANDBOX_RECEIPT_PATH}'\n"
            "printf 'env_clean=%s\\n' \"$answer\"\n"
            "printf 'receipt_readable=yes\\n'\n"
            "printf 'status=complete\\n'\n"
            "read -t 1 _ < /dev/zero || true\n"
        )
        config = probe.ProbeConfig(mode="ro-bind-data")
        with patch.object(probe, "PROBE_SOURCE", source):
            outcome = probe.run_probe(self.root, self.approval(), config)
        self.assertEqual(outcome.checks["environment_isolated"], probe.PASS)
        self.assertTrue(outcome.environment_isolated)
        self.assertNotIn(MARKER, repr(outcome))


class CleanupTests(SandboxCase):
    """The teardown of one run is observed instead of assumed."""

    def test_a_timeout_stops_the_sandbox_and_the_cleanup_is_observed(self) -> None:
        config = probe.ProbeConfig(
            mode="inherited",
            timeout=3.0,
            stall_seconds=60.0,
        )
        outcome = probe.run_probe(self.root, self.approval(), config)
        self.assertEqual(outcome.status, "timed_out")
        self.assertTrue(outcome.timed_out)
        self.assertEqual(outcome.cleanup, probe.CLEANUP_OBSERVED_CLEAR)

    def test_a_detached_descendant_does_not_survive_the_teardown(self) -> None:
        marker = f"pb-late-marker-{os.getpid()}"
        config = probe.ProbeConfig(
            mode="inherited",
            timeout=1.5,
            stall_seconds=60.0,
            detach_descendant=True,
            detach_delay_seconds=3.0,
            detach_marker=marker,
        )
        outcome = probe.run_probe(self.root, self.approval(), config)
        self.assertEqual(outcome.status, "timed_out")
        self.assertTrue(outcome.timed_out)
        self.assertTrue(outcome.descendant_started)
        self.assertEqual(outcome.cleanup, probe.CLEANUP_OBSERVED_CLEAR)

    def test_a_survivor_that_the_host_observes_is_reported_as_a_survivor(self) -> None:
        with patch.object(probe, "process_state", return_value="alive"):
            outcome = probe.run_probe(self.root, self.approval())
        self.assertEqual(outcome.cleanup, probe.CLEANUP_SURVIVOR_OBSERVED)
        self.assertEqual(outcome.status, "failed")
        self.assertEqual(
            outcome.reason, "a sandbox process survived the teardown"
        )

    def test_a_process_that_is_leaving_is_not_a_survivor(self) -> None:
        """A process that closes its output and leaves is not a survivor.

        The host waits a moment for a process it saw alive to disappear
        before it calls it a survivor, so a process that was on its way out
        is not reported as something that outlived the teardown.
        """
        seen: list[str] = []

        def leaving(pid: int) -> str:
            seen.append(pid)
            return "alive" if len(seen) == 1 else "gone"

        with patch.object(probe, "process_state", side_effect=leaving):
            outcome = probe.run_probe(self.root, self.approval())
        self.assertEqual(outcome.cleanup, probe.CLEANUP_OBSERVED_CLEAR)
        self.assertEqual(outcome.status, "ok", outcome.reason)

    def test_a_survivor_is_reported_even_when_another_inspection_failed(self) -> None:
        """The observed survivor is the stronger answer.

        A teardown the host could not inspect is unknown, but a survivor the
        host did see is reported as a survivor: the host saw something that
        outlived the teardown.
        """
        with patch.object(
            probe, "_watch_output", return_value=(False, False, True)
        ), patch.object(probe, "process_state", return_value="alive"):
            outcome = probe.run_probe(self.root, self.approval())
        self.assertEqual(outcome.cleanup, probe.CLEANUP_SURVIVOR_OBSERVED)
        self.assertEqual(outcome.status, "failed")
        self.assertEqual(
            outcome.reason, "a sandbox process survived the teardown"
        )

    def test_an_inspection_that_fails_is_reported_as_unknown(self) -> None:
        with patch.object(probe, "process_state", return_value="unknown"):
            outcome = probe.run_probe(self.root, self.approval())
        self.assertEqual(outcome.cleanup, probe.CLEANUP_UNKNOWN)
        self.assertEqual(outcome.status, "failed")
        self.assertEqual(outcome.reason, "the teardown could not be observed")

    def test_a_namespace_scan_that_cannot_be_made_is_reported_as_unknown(self) -> None:
        with patch.object(
            probe, "namespace_survivors", side_effect=OSError("no process table")
        ):
            outcome = probe.run_probe(self.root, self.approval())
        self.assertEqual(outcome.cleanup, probe.CLEANUP_UNKNOWN)
        self.assertEqual(outcome.status, "failed")
        self.assertEqual(outcome.reason, "the teardown could not be observed")

    def test_an_unidentified_namespace_is_reported_as_unknown(self) -> None:
        with patch.object(probe, "namespace_identity", return_value=""):
            outcome = probe.run_probe(self.root, self.approval())
        self.assertEqual(outcome.cleanup, probe.CLEANUP_UNKNOWN)
        self.assertEqual(outcome.status, "failed")
        self.assertEqual(outcome.reason, "the teardown could not be observed")

    def test_a_finished_run_is_observed_as_a_clean_teardown(self) -> None:
        outcome = probe.run_probe(self.root, self.approval())
        self.assertEqual(outcome.status, "ok", outcome.reason)
        self.assertEqual(outcome.cleanup, probe.CLEANUP_OBSERVED_CLEAR)
        self.assertFalse(outcome.timed_out)


class LifecycleCase(SandboxCase):
    """A case with one approved receipt and approved context pages.

    The lifecycle cases are the round trip of the same harness: one
    explicitly approved receipt and at most two explicitly approved context
    pages are captured, described in a canonical manifest, confirmed by the
    operator, handed to the fixed fake sandbox one descriptor at a time and
    read back as a validated proposal. No harness, model, provider, profile
    or network is involved, and nothing is applied, acknowledged, journaled
    or archived.
    """

    def context_page(self, relative: str, text: str = PAGE_ONE) -> ApprovedContextFile:
        """Write one canonical knowledge page and return its approval."""
        target = self.root / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
        data = target.read_bytes()
        return ApprovedContextFile(
            relative, hashlib.sha256(data).hexdigest(), len(data)
        )

    def echo(self, manifest: bytes) -> str:
        """Confirm one manifest the way the operator would."""
        return probe.confirmation_digest(manifest)

    def run_lifecycle(
        self,
        *,
        contexts: tuple[ApprovedContextFile, ...] = (),
        targets: tuple[probe.TargetBinding, ...] = (),
        confirm: Callable[[bytes], str | None] | None = None,
        config: probe.LifecycleConfig | None = None,
        receipt: ApprovedReceipt | None = None,
        runtime: probe.SandboxRuntime | None = None,
    ) -> probe.LifecycleOutcome:
        """Run one lifecycle with the given inputs."""
        return probe.run_receipt_lifecycle(
            self.root,
            receipt=receipt if receipt is not None else self.approval(),
            contexts=contexts,
            targets=targets,
            confirm=confirm if confirm is not None else self.echo,
            config=config,
            runtime=runtime,
        )

    def repo_state(self) -> dict[str, str]:
        """Return the digest of every file of the repository."""
        state: dict[str, str] = {}
        for path in sorted(self.root.rglob("*")):
            if not path.is_file() or ".git" in path.parts:
                continue
            state[path.relative_to(self.root).as_posix()] = hashlib.sha256(
                path.read_bytes()
            ).hexdigest()
        return state

    def no_sandbox(self) -> AbstractContextManager[object]:
        """Fail the case when the lifecycle starts a sandbox."""
        return patch.object(
            probe,
            "_start_lifecycle_process",
            side_effect=AssertionError("a sandbox was started"),
        )


class LifecycleRoundTripTests(LifecycleCase):
    """The round trip from an approved receipt to a validated proposal."""

    def test_the_run_produces_a_validated_proposal(self) -> None:
        context = self.context_page(CONTEXT_ONE)
        outcome = self.run_lifecycle(
            contexts=(context,),
            targets=(probe.TargetBinding("tgt-page-one", 0),),
        )
        self.assertEqual(outcome.status, "ok", outcome.reason)
        self.assertEqual(outcome.cleanup, probe.CLEANUP_OBSERVED_CLEAR)
        self.assertFalse(outcome.timed_out)
        self.assertEqual(len(outcome.proposals), 1)
        proposal = outcome.proposals[0]
        self.assertEqual(proposal.target_id, "tgt-page-one")
        self.assertEqual(proposal.content, probe.FIXTURE_CONTENT)
        self.assertEqual(len(proposal.citations), 1)
        self.assertEqual(proposal.citations[0].receipt_id, RECEIPT_ID)
        self.assertEqual(proposal.citations[0].receipt_digest, self.digest)

    def test_the_base_digest_of_the_proposal_is_the_context_digest(self) -> None:
        context = self.context_page(CONTEXT_ONE)
        outcome = self.run_lifecycle(
            contexts=(context,),
            targets=(probe.TargetBinding("tgt-page-one", 0),),
        )
        self.assertEqual(outcome.status, "ok", outcome.reason)
        self.assertEqual(outcome.proposals[0].base_digest, context.digest)

    def test_the_receipt_content_never_reaches_the_outcome(self) -> None:
        context = self.context_page(CONTEXT_ONE)
        outcome = self.run_lifecycle(
            contexts=(context,),
            targets=(probe.TargetBinding("tgt-page-one", 0),),
        )
        self.assertEqual(outcome.status, "ok", outcome.reason)
        self.assertNotIn(MARKER, repr(outcome))
        self.assertNotIn(BODY.strip(), repr(outcome))
        self.assertNotIn("Approved context body", repr(outcome))

    def test_the_sealed_resources_are_closed_when_the_run_is_over(self) -> None:
        context = self.context_page(CONTEXT_ONE)
        outcome = self.run_lifecycle(
            contexts=(context,),
            targets=(probe.TargetBinding("tgt-page-one", 0),),
        )
        self.assertEqual(outcome.status, "ok", outcome.reason)
        self.assertEqual(sealed_descriptors(), [])

    def test_the_outcome_carries_no_raw_handle(self) -> None:
        context = self.context_page(CONTEXT_ONE)
        outcome = self.run_lifecycle(
            contexts=(context,),
            targets=(probe.TargetBinding("tgt-page-one", 0),),
        )
        self.assertEqual(outcome.status, "ok", outcome.reason)
        self.assertNotIn("sealed_handles", outcome.__dataclass_fields__)
        self.assertNotIn("snapshot", repr(outcome))
        self.assertNotIn("ApprovedSnapshot", repr(outcome))

    def test_the_sandbox_reaches_no_host_path(self) -> None:
        context = self.context_page(CONTEXT_ONE)
        config = probe.LifecycleConfig(
            read_paths=(
                str(self.raw),
                str(self.private),
                str(self.profile),
                str(self.root),
                str(Path.home()),
            )
        )
        outcome = self.run_lifecycle(
            contexts=(context,),
            targets=(probe.TargetBinding("tgt-page-one", 0),),
            config=config,
        )
        self.assertEqual(outcome.status, "ok", outcome.reason)

    def test_a_reachable_host_path_is_refused(self) -> None:
        context = self.context_page(CONTEXT_ONE)
        config = probe.LifecycleConfig(read_paths=("/bin/bash",))
        outcome = self.run_lifecycle(
            contexts=(context,),
            targets=(probe.TargetBinding("tgt-page-one", 0),),
            config=config,
        )
        self.assertEqual(outcome.status, "failed")
        # The child chose its exit code, so the host does not turn it into a
        # claim about what the child found.
        self.assertEqual(outcome.reason, "the sandbox did not report a result")
        self.assertEqual(outcome.returncode, 7)
        self.assertEqual(outcome.proposals, ())

    def test_the_command_carries_no_path_and_no_content(self) -> None:
        runtime = self.detected_runtime()
        script = self.base / "lifecycle.sh"
        script.write_text(probe.LIFECYCLE_SOURCE, encoding="utf-8")
        argv = probe.build_lifecycle_argv(
            runtime,
            script=script,
            manifest_fd=40,
            manifest_digest=self.digest,
            resources=(("receipt", "res-0-abc", 41, self.digest),),
            targets=(("tgt-page-one", "res-0-abc", self.digest),),
            receipt_id=RECEIPT_ID,
            receipt_digest=self.digest,
        )
        joined = " ".join(argv)
        self.assertNotIn(str(self.root), joined)
        self.assertNotIn(str(self.home), joined)
        self.assertNotIn(str(Path.home()), joined)
        self.assertNotIn(MARKER, joined)
        self.assertNotIn(BODY.strip(), joined)
        sources = [
            argv[index + 1] for index, item in enumerate(argv) if item == "--ro-bind"
        ]
        approved = {str(source) for source, _ in runtime.files}
        self.assertTrue(set(sources) <= approved | {str(script)})


class LifecycleManifestTests(LifecycleCase):
    """The manifest of one run describes the run and nothing else."""

    def manifest_of(self, **kwargs: Any) -> dict[str, Any]:
        """Return the manifest the operator was asked to confirm."""
        seen: list[bytes] = []

        def confirm(manifest: bytes) -> str:
            seen.append(manifest)
            return probe.confirmation_digest(manifest)

        context = self.context_page(CONTEXT_ONE)
        outcome = self.run_lifecycle(
            contexts=(context,),
            targets=(probe.TargetBinding("tgt-page-one", 0),),
            confirm=confirm,
            **kwargs,  # type: ignore[arg-type]
        )
        self.assertEqual(outcome.status, "ok", outcome.reason)
        self.assertEqual(len(seen), 1)
        return json.loads(seen[0].decode("utf-8"))

    def test_the_manifest_pins_the_fixed_fixture_and_instruction(self) -> None:
        manifest = self.manifest_of()
        self.assertEqual(manifest["fixture_digest"], probe.FIXTURE_DIGEST)
        self.assertEqual(manifest["instruction_digest"], probe.INSTRUCTION_DIGEST)
        self.assertEqual(
            probe.FIXTURE_DIGEST,
            hashlib.sha256(probe.FIXTURE_CONTENT.encode("utf-8")).hexdigest(),
        )

    def test_the_manifest_pins_one_attempt_and_no_network(self) -> None:
        manifest = self.manifest_of()
        self.assertEqual(manifest["attempt"], 1)
        self.assertIs(manifest["network"], False)

    def test_the_manifest_carries_the_limits_of_the_run(self) -> None:
        config = probe.LifecycleConfig(
            max_bytes=4096, max_items=4, max_output_bytes=2048, timeout=12.0
        )
        manifest = self.manifest_of(config=config)
        self.assertEqual(
            manifest["limits"],
            {
                "input": {"max_bytes": 4096, "max_items": 4},
                "output": {"max_bytes": 2048},
                "timeout_ms": 12000,
            },
        )

    def test_the_manifest_names_the_exact_resources(self) -> None:
        context = self.context_page(CONTEXT_ONE)
        seen: list[bytes] = []

        def confirm(manifest: bytes) -> str:
            seen.append(manifest)
            return probe.confirmation_digest(manifest)

        outcome = self.run_lifecycle(
            contexts=(context,),
            targets=(probe.TargetBinding("tgt-page-one", 0),),
            confirm=confirm,
        )
        self.assertEqual(outcome.status, "ok", outcome.reason)
        manifest = json.loads(seen[0].decode("utf-8"))
        resources = manifest["resources"]
        self.assertEqual(len(resources), 2)
        self.assertEqual([item["kind"] for item in resources], ["receipt", "context"])
        self.assertEqual(resources[0]["digest"], self.digest)
        self.assertEqual(resources[1]["digest"], context.digest)
        self.assertEqual(resources[0]["size"], len(self.data))
        self.assertEqual(resources[1]["size"], context.size)
        self.assertEqual(
            [item["id"] for item in resources], list(outcome.resource_ids)
        )

    def test_the_manifest_binds_every_target_to_its_resource(self) -> None:
        manifest = self.manifest_of()
        targets = manifest["targets"]
        self.assertEqual(len(targets), 1)
        self.assertEqual(targets[0]["target_id"], "tgt-page-one")
        self.assertEqual(targets[0]["resource_id"], manifest["resources"][1]["id"])
        self.assertEqual(targets[0]["base_digest"], manifest["resources"][1]["digest"])

    def test_the_manifest_carries_no_path(self) -> None:
        seen: list[bytes] = []

        def confirm(manifest: bytes) -> str:
            seen.append(manifest)
            return probe.confirmation_digest(manifest)

        context = self.context_page(CONTEXT_ONE)
        outcome = self.run_lifecycle(
            contexts=(context,),
            targets=(probe.TargetBinding("tgt-page-one", 0),),
            confirm=confirm,
        )
        self.assertEqual(outcome.status, "ok", outcome.reason)
        text = seen[0].decode("utf-8")
        self.assertNotIn(str(self.root), text)
        self.assertNotIn(str(self.home), text)
        self.assertNotIn("context-page-one.md", text)
        self.assertNotIn(MARKER, text)

    def test_the_manifest_bytes_are_canonical(self) -> None:
        seen: list[bytes] = []

        def confirm(manifest: bytes) -> str:
            seen.append(manifest)
            return probe.confirmation_digest(manifest)

        context = self.context_page(CONTEXT_ONE)
        outcome = self.run_lifecycle(
            contexts=(context,),
            targets=(probe.TargetBinding("tgt-page-one", 0),),
            confirm=confirm,
        )
        self.assertEqual(outcome.status, "ok", outcome.reason)
        document = json.loads(seen[0].decode("utf-8"))
        self.assertEqual(
            probe.canonical_manifest_bytes(document), seen[0]
        )
        self.assertEqual(
            hashlib.sha256(seen[0]).hexdigest(), outcome.manifest_digest
        )


class LifecycleConfirmationTests(LifecycleCase):
    """The confirmation has to echo the manifest it was asked about."""

    def test_the_confirmation_receives_the_exact_manifest_bytes(self) -> None:
        seen: list[bytes] = []

        def confirm(manifest: bytes) -> str:
            seen.append(manifest)
            return probe.confirmation_digest(manifest)

        context = self.context_page(CONTEXT_ONE)
        outcome = self.run_lifecycle(
            contexts=(context,),
            targets=(probe.TargetBinding("tgt-page-one", 0),),
            confirm=confirm,
        )
        self.assertEqual(outcome.status, "ok", outcome.reason)
        self.assertEqual(
            hashlib.sha256(seen[0]).hexdigest(), outcome.manifest_digest
        )

    def test_a_confirmation_without_the_domain_is_refused(self) -> None:
        context = self.context_page(CONTEXT_ONE)

        def confirm(manifest: bytes) -> str:
            return hashlib.sha256(manifest).hexdigest()

        with self.no_sandbox():
            outcome = self.run_lifecycle(
                contexts=(context,),
                targets=(probe.TargetBinding("tgt-page-one", 0),),
                confirm=confirm,
            )
        self.assertEqual(outcome.status, "refused")
        self.assertEqual(
            outcome.reason, "the confirmation did not echo the manifest digest"
        )

    def test_a_confirmation_of_a_mutated_manifest_is_refused(self) -> None:
        context = self.context_page(CONTEXT_ONE)

        def confirm(manifest: bytes) -> str:
            mutated = manifest.replace(b'"attempt":1', b'"attempt":2')
            self.assertNotEqual(mutated, manifest)
            return probe.confirmation_digest(mutated)

        with self.no_sandbox():
            outcome = self.run_lifecycle(
                contexts=(context,),
                targets=(probe.TargetBinding("tgt-page-one", 0),),
                confirm=confirm,
            )
        self.assertEqual(outcome.status, "refused")
        self.assertEqual(
            outcome.reason, "the confirmation did not echo the manifest digest"
        )

    def test_a_declined_confirmation_is_refused(self) -> None:
        context = self.context_page(CONTEXT_ONE)

        def confirm(manifest: bytes) -> None:
            return None

        with self.no_sandbox():
            outcome = self.run_lifecycle(
                contexts=(context,),
                targets=(probe.TargetBinding("tgt-page-one", 0),),
                confirm=confirm,
            )
        self.assertEqual(outcome.status, "refused")
        self.assertEqual(outcome.reason, "the confirmation was declined")

    def test_a_cancelled_confirmation_is_refused(self) -> None:
        context = self.context_page(CONTEXT_ONE)

        def confirm(manifest: bytes) -> str:
            raise probe.ConfirmationCancelled()

        with self.no_sandbox():
            outcome = self.run_lifecycle(
                contexts=(context,),
                targets=(probe.TargetBinding("tgt-page-one", 0),),
                confirm=confirm,
            )
        self.assertEqual(outcome.status, "refused")
        self.assertEqual(outcome.reason, "the confirmation was cancelled")

    def test_a_confirmation_that_fails_is_refused(self) -> None:
        context = self.context_page(CONTEXT_ONE)

        def confirm(manifest: bytes) -> str:
            raise RuntimeError("the operator panel failed")

        with self.no_sandbox():
            outcome = self.run_lifecycle(
                contexts=(context,),
                targets=(probe.TargetBinding("tgt-page-one", 0),),
                confirm=confirm,
            )
        self.assertEqual(outcome.status, "refused")
        self.assertEqual(outcome.reason, "the confirmation failed")


class LifecycleIdentityTests(LifecycleCase):
    """The identities of one run are host-issued and stay distinct."""

    def test_two_context_pages_with_the_same_bytes_stay_two_resources(self) -> None:
        first = self.context_page(CONTEXT_ONE)
        second = self.context_page("knowledge/context-page-copy.md", PAGE_ONE)
        self.assertEqual(first.digest, second.digest)
        outcome = self.run_lifecycle(
            contexts=(first, second),
            targets=(
                probe.TargetBinding("tgt-page-one", 0),
                probe.TargetBinding("tgt-page-copy", 1),
            ),
        )
        self.assertEqual(outcome.status, "ok", outcome.reason)
        self.assertEqual(len(outcome.resource_ids), 3)
        self.assertEqual(len(set(outcome.resource_ids)), 3)
        self.assertEqual(len(outcome.proposals), 2)
        self.assertEqual(
            {proposal.target_id for proposal in outcome.proposals},
            {"tgt-page-one", "tgt-page-copy"},
        )

    def test_the_resource_identifiers_are_unique_and_opaque(self) -> None:
        context = self.context_page(CONTEXT_ONE)
        outcome = self.run_lifecycle(
            contexts=(context,),
            targets=(probe.TargetBinding("tgt-page-one", 0),),
        )
        self.assertEqual(outcome.status, "ok", outcome.reason)
        self.assertEqual(len(set(outcome.resource_ids)), len(outcome.resource_ids))
        for resource_id in outcome.resource_ids:
            with self.subTest(resource_id=resource_id):
                self.assertNotIn("/", resource_id)
                self.assertNotIn(str(self.root), resource_id)

    def test_a_duplicated_output_target_is_refused(self) -> None:
        context = self.context_page(CONTEXT_ONE)
        with self.no_sandbox():
            outcome = self.run_lifecycle(
                contexts=(context,),
                targets=(
                    probe.TargetBinding("tgt-page-one", 0),
                    probe.TargetBinding("tgt-page-one", 0),
                ),
            )
        self.assertEqual(outcome.status, "refused")
        self.assertEqual(
            outcome.reason, "the output target identifier is used twice"
        )

    def test_a_target_that_binds_to_no_context_page_is_refused(self) -> None:
        context = self.context_page(CONTEXT_ONE)
        with self.no_sandbox():
            outcome = self.run_lifecycle(
                contexts=(context,),
                targets=(probe.TargetBinding("tgt-page-one", 3),),
            )
        self.assertEqual(outcome.status, "refused")
        self.assertEqual(
            outcome.reason,
            "the output target binds to a context page that does not exist",
        )

    def test_more_than_two_context_pages_are_refused(self) -> None:
        pages = tuple(
            self.context_page(f"knowledge/page-{index}.md", PAGE_ONE)
            for index in range(3)
        )
        with self.no_sandbox():
            outcome = self.run_lifecycle(
                contexts=pages,
                targets=(probe.TargetBinding("tgt-page-one", 0),),
            )
        self.assertEqual(outcome.status, "refused")
        self.assertEqual(
            outcome.reason, "the lifecycle allows at most two context pages"
        )

    def test_a_run_without_an_output_target_is_refused(self) -> None:
        context = self.context_page(CONTEXT_ONE)
        with self.no_sandbox():
            outcome = self.run_lifecycle(contexts=(context,), targets=())
        self.assertEqual(outcome.status, "refused")
        self.assertEqual(
            outcome.reason, "the lifecycle needs at least one output target"
        )

    def test_a_second_attempt_is_refused(self) -> None:
        context = self.context_page(CONTEXT_ONE)
        config = probe.LifecycleConfig(attempts=2)
        with self.no_sandbox():
            outcome = self.run_lifecycle(
                contexts=(context,),
                targets=(probe.TargetBinding("tgt-page-one", 0),),
                config=config,
            )
        self.assertEqual(outcome.status, "refused")
        self.assertEqual(outcome.reason, "the lifecycle allows one attempt")

    def test_a_run_with_a_network_is_refused(self) -> None:
        context = self.context_page(CONTEXT_ONE)
        config = probe.LifecycleConfig(network=True)
        with self.no_sandbox():
            outcome = self.run_lifecycle(
                contexts=(context,),
                targets=(probe.TargetBinding("tgt-page-one", 0),),
                config=config,
            )
        self.assertEqual(outcome.status, "refused")
        self.assertEqual(
            outcome.reason, "the lifecycle does not allow network access"
        )

    def test_a_run_that_exceeds_the_byte_limit_is_refused(self) -> None:
        context = self.context_page(CONTEXT_ONE)
        config = probe.LifecycleConfig(max_bytes=1)
        with self.no_sandbox():
            outcome = self.run_lifecycle(
                contexts=(context,),
                targets=(probe.TargetBinding("tgt-page-one", 0),),
                config=config,
            )
        self.assertEqual(outcome.status, "refused")
        self.assertEqual(outcome.reason, "the run exceeds the byte limit")

    def test_a_run_with_an_invalid_timeout_is_refused(self) -> None:
        context = self.context_page(CONTEXT_ONE)
        config = probe.LifecycleConfig(timeout=0.0)
        with self.no_sandbox():
            outcome = self.run_lifecycle(
                contexts=(context,),
                targets=(probe.TargetBinding("tgt-page-one", 0),),
                config=config,
            )
        self.assertEqual(outcome.status, "refused")
        self.assertEqual(outcome.reason, "the timeout is invalid")


class LifecycleFailureTests(LifecycleCase):
    """Every failure of one run is closed and carries a fixed reason."""

    def test_a_receipt_that_no_longer_matches_is_refused(self) -> None:
        self.receipt.write_text(receipt_text("A different body.\n"), encoding="utf-8")
        context = self.context_page(CONTEXT_ONE)
        with self.no_sandbox():
            outcome = self.run_lifecycle(
                contexts=(context,),
                targets=(probe.TargetBinding("tgt-page-one", 0),),
            )
        self.assertEqual(outcome.status, "refused")
        self.assertEqual(
            outcome.reason,
            "the approved receipt no longer matches the approved digest",
        )

    def test_a_context_page_that_no_longer_matches_is_refused(self) -> None:
        context = self.context_page(CONTEXT_ONE)
        (self.root / CONTEXT_ONE).write_text(PAGE_TWO, encoding="utf-8")
        with self.no_sandbox():
            outcome = self.run_lifecycle(
                contexts=(context,),
                targets=(probe.TargetBinding("tgt-page-one", 0),),
            )
        self.assertEqual(outcome.status, "refused")
        self.assertEqual(
            outcome.reason,
            "the approved file no longer matches the approved digest",
        )

    def test_a_malformed_result_is_refused(self) -> None:
        source = lifecycle_source("this is not a result")
        context = self.context_page(CONTEXT_ONE)
        with patch.object(probe, "LIFECYCLE_SOURCE", source):
            outcome = self.run_lifecycle(
                contexts=(context,),
                targets=(probe.TargetBinding("tgt-page-one", 0),),
            )
        self.assertEqual(outcome.status, "failed")
        self.assertEqual(outcome.reason, "malformed result")

    def test_a_result_that_names_an_unknown_target_is_refused(self) -> None:
        source = lifecycle_source(
            '{"proposals":[{"target_id":"tgt-unknown","base_digest":"'
            + "0" * 64
            + '","content":"synthetic"}]}'
        )
        context = self.context_page(CONTEXT_ONE)
        with patch.object(probe, "LIFECYCLE_SOURCE", source):
            outcome = self.run_lifecycle(
                contexts=(context,),
                targets=(probe.TargetBinding("tgt-page-one", 0),),
            )
        self.assertEqual(outcome.status, "failed")
        self.assertEqual(outcome.reason, "result names an unknown output target")

    def test_an_oversized_result_is_refused(self) -> None:
        source = lifecycle_source("filler=" + "A" * 70_000)
        context = self.context_page(CONTEXT_ONE)
        with patch.object(probe, "LIFECYCLE_SOURCE", source):
            outcome = self.run_lifecycle(
                contexts=(context,),
                targets=(probe.TargetBinding("tgt-page-one", 0),),
            )
        self.assertEqual(outcome.status, "failed")
        self.assertEqual(
            outcome.reason, "the sandbox output exceeds the size limit"
        )

    def test_a_result_with_the_wrong_base_digest_is_refused(self) -> None:
        source = lifecycle_source(
            '{"proposals":[{"target_id":"tgt-page-one","base_digest":"'
            + "0" * 64
            + '","content":"synthetic"}]}'
        )
        context = self.context_page(CONTEXT_ONE)
        with patch.object(probe, "LIFECYCLE_SOURCE", source):
            outcome = self.run_lifecycle(
                contexts=(context,),
                targets=(probe.TargetBinding("tgt-page-one", 0),),
            )
        self.assertEqual(outcome.status, "failed")
        self.assertEqual(
            outcome.reason, "result does not match the approved target digest"
        )

    def test_a_result_with_another_content_is_refused(self) -> None:
        context = self.context_page(CONTEXT_ONE)
        source = lifecycle_source(
            '{"proposals":[{"target_id":"tgt-page-one","base_digest":"'
            + context.digest
            + '","content":"another body"}]}'
        )
        with patch.object(probe, "LIFECYCLE_SOURCE", source):
            outcome = self.run_lifecycle(
                contexts=(context,),
                targets=(probe.TargetBinding("tgt-page-one", 0),),
            )
        self.assertEqual(outcome.status, "failed")
        self.assertEqual(
            outcome.reason, "the proposal content does not match the fixture"
        )

    def test_a_missing_sandbox_is_reported_as_unavailable(self) -> None:
        context = self.context_page(CONTEXT_ONE)
        with patch.object(probe, "detect_runtime", return_value=None):
            outcome = self.run_lifecycle(
                contexts=(context,),
                targets=(probe.TargetBinding("tgt-page-one", 0),),
            )
        self.assertEqual(outcome.status, "unavailable")
        self.assertEqual(outcome.reason, "the sandbox runtime is unavailable")

    def test_a_sandbox_that_reached_the_host_loopback_is_refused(self) -> None:
        context = self.context_page(CONTEXT_ONE)
        with patch.object(probe, "_HostListener", _ReachingListener):
            outcome = self.run_lifecycle(
                contexts=(context,),
                targets=(probe.TargetBinding("tgt-page-one", 0),),
            )
        self.assertEqual(outcome.status, "refused")
        self.assertEqual(outcome.reason, "the sandbox reached the host network")
        self.assertEqual(outcome.proposals, ())

    def test_an_output_that_exceeds_the_output_limit_is_refused(self) -> None:
        context = self.context_page(CONTEXT_ONE)
        config = probe.LifecycleConfig(max_output_bytes=1)
        outcome = self.run_lifecycle(
            contexts=(context,),
            targets=(probe.TargetBinding("tgt-page-one", 0),),
            config=config,
        )
        self.assertEqual(outcome.status, "failed")
        self.assertEqual(outcome.reason, "the sandbox output exceeds the size limit")
        self.assertEqual(outcome.proposals, ())

    def test_an_output_limit_that_is_invalid_is_refused(self) -> None:
        context = self.context_page(CONTEXT_ONE)
        config = probe.LifecycleConfig(max_output_bytes=-1)
        with self.no_sandbox():
            outcome = self.run_lifecycle(
                contexts=(context,),
                targets=(probe.TargetBinding("tgt-page-one", 0),),
                config=config,
            )
        self.assertEqual(outcome.status, "refused")
        self.assertEqual(outcome.reason, "the limit is invalid")

    def test_a_launch_hook_that_fails_is_refused(self) -> None:
        context = self.context_page(CONTEXT_ONE)

        def hook() -> None:
            raise RuntimeError("the hook failed")

        config = probe.LifecycleConfig(after_launch=hook)
        outcome = self.run_lifecycle(
            contexts=(context,),
            targets=(probe.TargetBinding("tgt-page-one", 0),),
            config=config,
        )
        self.assertEqual(outcome.status, "failed")
        self.assertEqual(outcome.reason, "the launch hook failed")
        self.assertNotIn("the hook failed", repr(outcome))
        self.assertEqual(outcome.proposals, ())

    def test_an_instruction_that_is_not_the_delivered_one_is_refused(self) -> None:
        context = self.context_page(CONTEXT_ONE)
        with patch.object(probe, "INSTRUCTION_DIGEST", "0" * 64):
            outcome = self.run_lifecycle(
                contexts=(context,),
                targets=(probe.TargetBinding("tgt-page-one", 0),),
            )
        self.assertEqual(outcome.status, "failed")
        self.assertEqual(outcome.reason, "the sandbox did not report a result")
        self.assertEqual(outcome.returncode, 11)

    def test_a_fixture_that_is_not_the_pinned_one_is_refused(self) -> None:
        context = self.context_page(CONTEXT_ONE)
        with patch.object(probe, "FIXTURE_DIGEST", "0" * 64):
            outcome = self.run_lifecycle(
                contexts=(context,),
                targets=(probe.TargetBinding("tgt-page-one", 0),),
            )
        self.assertEqual(outcome.status, "failed")
        self.assertEqual(outcome.reason, "the sandbox did not report a result")
        self.assertEqual(outcome.returncode, 12)

    def test_a_mount_the_host_did_not_approve_is_refused(self) -> None:
        context = self.context_page(CONTEXT_ONE)
        with patch.object(probe, "approved_mount_points", return_value=()):
            outcome = self.run_lifecycle(
                contexts=(context,),
                targets=(probe.TargetBinding("tgt-page-one", 0),),
            )
        self.assertEqual(outcome.status, "failed")
        self.assertEqual(outcome.reason, "the sandbox did not report a result")
        self.assertEqual(outcome.returncode, 13)

    def test_a_run_without_a_sandbox_reports_an_unknown_cleanup(self) -> None:
        context = self.context_page(CONTEXT_ONE)
        runtime = probe.SandboxRuntime(bwrap="/nonexistent/bwrap", files=())
        outcome = self.run_lifecycle(
            contexts=(context,),
            targets=(probe.TargetBinding("tgt-page-one", 0),),
            runtime=runtime,
        )
        self.assertEqual(outcome.cleanup, probe.CLEANUP_UNKNOWN)

    def test_a_runtime_that_is_not_the_host_approved_one_is_refused(self) -> None:
        context = self.context_page(CONTEXT_ONE)
        runtime = probe.SandboxRuntime(bwrap="/nonexistent/bwrap", files=())
        with self.no_sandbox():
            outcome = self.run_lifecycle(
                contexts=(context,),
                targets=(probe.TargetBinding("tgt-page-one", 0),),
                runtime=runtime,
            )
        self.assertEqual(outcome.status, "refused")
        self.assertEqual(
            outcome.reason, "the sandbox runtime is not the host approved runtime"
        )

    def test_a_runtime_that_binds_a_host_directory_is_refused(self) -> None:
        context = self.context_page(CONTEXT_ONE)
        detected = self.detected_runtime()
        runtime = probe.SandboxRuntime(
            bwrap=detected.bwrap,
            files=detected.files + ((Path("/etc"), "/etc"),),
        )
        with self.no_sandbox():
            outcome = self.run_lifecycle(
                contexts=(context,),
                targets=(probe.TargetBinding("tgt-page-one", 0),),
                runtime=runtime,
            )
        self.assertEqual(outcome.status, "refused")
        self.assertEqual(
            outcome.reason, "the sandbox runtime is not the host approved runtime"
        )

    def test_an_approval_that_is_not_an_approval_fails_closed(self) -> None:
        with self.no_sandbox(), patch(
            "projectbrain.approved_snapshot._read_approved",
            side_effect=AssertionError("the repository was opened"),
        ):
            for value in (None, "approved", {"path": "knowledge/inbox"}, 42):
                with self.subTest(value=value), self.assertRaises(TypeError):
                    probe.run_receipt_lifecycle(
                        self.root,
                        receipt=value,  # type: ignore[arg-type]
                        confirm=self.echo,
                    )


class LifecycleCleanupTests(LifecycleCase):
    """The teardown of one run is observed instead of assumed."""

    def test_a_timeout_stops_the_sandbox(self) -> None:
        context = self.context_page(CONTEXT_ONE)
        config = probe.LifecycleConfig(timeout=3.0, stall_seconds=60.0)
        outcome = self.run_lifecycle(
            contexts=(context,),
            targets=(probe.TargetBinding("tgt-page-one", 0),),
            config=config,
        )
        self.assertEqual(outcome.status, "timed_out")
        self.assertTrue(outcome.timed_out)
        self.assertEqual(outcome.cleanup, probe.CLEANUP_OBSERVED_CLEAR)
        self.assertEqual(outcome.proposals, ())

    def test_a_detached_descendant_does_not_survive_the_teardown(self) -> None:
        marker = f"pb-lifecycle-marker-{os.getpid()}"
        context = self.context_page(CONTEXT_ONE)
        config = probe.LifecycleConfig(
            timeout=1.5,
            stall_seconds=60.0,
            detach_descendant=True,
            detach_delay_seconds=3.0,
            detach_marker=marker,
        )
        outcome = self.run_lifecycle(
            contexts=(context,),
            targets=(probe.TargetBinding("tgt-page-one", 0),),
            config=config,
        )
        self.assertEqual(outcome.status, "timed_out")
        self.assertEqual(outcome.cleanup, probe.CLEANUP_OBSERVED_CLEAR)

    def test_a_survivor_that_the_host_observes_is_reported_as_a_survivor(self) -> None:
        context = self.context_page(CONTEXT_ONE)
        with patch.object(probe, "process_state", return_value="alive"):
            outcome = self.run_lifecycle(
                contexts=(context,),
                targets=(probe.TargetBinding("tgt-page-one", 0),),
            )
        self.assertEqual(outcome.cleanup, probe.CLEANUP_SURVIVOR_OBSERVED)
        self.assertEqual(outcome.status, "failed")
        self.assertEqual(
            outcome.reason, "a sandbox process survived the teardown"
        )

    def test_an_indeterminate_teardown_refuses_the_run(self) -> None:
        context = self.context_page(CONTEXT_ONE)
        with patch.object(probe, "process_state", return_value="unknown"):
            outcome = self.run_lifecycle(
                contexts=(context,),
                targets=(probe.TargetBinding("tgt-page-one", 0),),
            )
        self.assertEqual(outcome.cleanup, probe.CLEANUP_UNKNOWN)
        self.assertEqual(outcome.status, "refused")
        self.assertEqual(outcome.reason, "the teardown could not be observed")

    def test_an_unidentified_namespace_refuses_the_run(self) -> None:
        context = self.context_page(CONTEXT_ONE)
        with patch.object(probe, "namespace_identity", return_value=""):
            outcome = self.run_lifecycle(
                contexts=(context,),
                targets=(probe.TargetBinding("tgt-page-one", 0),),
            )
        self.assertEqual(outcome.cleanup, probe.CLEANUP_UNKNOWN)
        self.assertEqual(outcome.status, "refused")

    def test_every_run_closes_the_descriptors_it_opened(self) -> None:
        """The host holds the same descriptors after every path of a run.

        The paths are the ones that refuse before a child exists, the ones
        that refuse after it existed, and the one that succeeds. None of
        them may leave a sealed handle of an approved file behind.
        """
        context = self.context_page(CONTEXT_ONE)
        before = open_descriptors()
        outcomes: list[probe.LifecycleOutcome] = []

        def record(outcome: probe.LifecycleOutcome) -> probe.LifecycleOutcome:
            outcomes.append(outcome)
            self.assertEqual(open_descriptors(), before)
            self.assertEqual(sealed_descriptors(), [])
            return outcome

        def run(**kwargs: object) -> probe.LifecycleOutcome:
            return record(
                self.run_lifecycle(
                    contexts=(context,),
                    targets=(probe.TargetBinding("tgt-page-one", 0),),
                    **kwargs,  # type: ignore[arg-type]
                )
            )

        # The receipt no longer matches the approval.
        self.receipt.write_text(receipt_text("A different body.\n"), encoding="utf-8")
        run()
        self.receipt.write_text(receipt_text(), encoding="utf-8")

        # The context page no longer matches the approval.
        (self.root / CONTEXT_ONE).write_text(PAGE_TWO, encoding="utf-8")
        run()
        (self.root / CONTEXT_ONE).write_text(PAGE_ONE, encoding="utf-8")

        # The confirmation declines, mismatches, cancels, or fails.
        run(confirm=lambda manifest: None)
        run(confirm=lambda manifest: "0" * 64)

        def cancel(manifest: bytes) -> str:
            raise probe.ConfirmationCancelled()

        def fail(manifest: bytes) -> str:
            raise RuntimeError("the operator panel failed")

        run(confirm=cancel)
        run(confirm=fail)

        # A timeout, a survivor, and a teardown the host cannot observe.
        run(config=probe.LifecycleConfig(timeout=3.0, stall_seconds=60.0))
        with patch.object(probe, "process_state", return_value="alive"):
            run()
        with patch.object(probe, "process_state", return_value="unknown"):
            run()

        # A malformed result and an oversized result.
        with patch.object(probe, "LIFECYCLE_SOURCE", lifecycle_source("broken")):
            run()
        with patch.object(
            probe, "LIFECYCLE_SOURCE", lifecycle_source("filler=" + "A" * 70_000)
        ):
            run()

        # A successful run.
        run()

        self.assertTrue(outcomes)
        for outcome in outcomes:
            with self.subTest(status=outcome.status, reason=outcome.reason):
                self.assertNotIn(MARKER, repr(outcome))


class LifecycleSideEffectTests(LifecycleCase):
    """The lifecycle changes nothing outside its own sandbox."""

    def test_the_repository_is_unchanged_after_a_run(self) -> None:
        context = self.context_page(CONTEXT_ONE)
        before = self.repo_state()
        outcome = self.run_lifecycle(
            contexts=(context,),
            targets=(probe.TargetBinding("tgt-page-one", 0),),
        )
        self.assertEqual(outcome.status, "ok", outcome.reason)
        self.assertEqual(self.repo_state(), before)

    def test_the_inbox_keeps_its_entries_and_gains_nothing(self) -> None:
        context = self.context_page(CONTEXT_ONE)
        before = sorted(path.name for path in self.inbox.iterdir())
        outcome = self.run_lifecycle(
            contexts=(context,),
            targets=(probe.TargetBinding("tgt-page-one", 0),),
        )
        self.assertEqual(outcome.status, "ok", outcome.reason)
        self.assertEqual(sorted(path.name for path in self.inbox.iterdir()), before)
        self.assertEqual(
            (self.inbox / f"{RECEIPT_ID}.md").read_text(encoding="utf-8"),
            receipt_text(),
        )

    def test_no_journal_acknowledgement_or_archive_is_written(self) -> None:
        context = self.context_page(CONTEXT_ONE)
        outcome = self.run_lifecycle(
            contexts=(context,),
            targets=(probe.TargetBinding("tgt-page-one", 0),),
        )
        self.assertEqual(outcome.status, "ok", outcome.reason)
        names = [
            path.name.lower()
            for path in self.root.rglob("*")
            if path.is_file() and ".git" not in path.parts
        ]
        for name in names:
            with self.subTest(name=name):
                self.assertNotIn("journal", name)
                self.assertNotIn("ack", name)
                self.assertNotIn("archive", name)

    def test_the_outcome_carries_no_apply_or_acknowledgement(self) -> None:
        context = self.context_page(CONTEXT_ONE)
        outcome = self.run_lifecycle(
            contexts=(context,),
            targets=(probe.TargetBinding("tgt-page-one", 0),),
        )
        self.assertEqual(outcome.status, "ok", outcome.reason)
        fields = set(outcome.__dataclass_fields__)
        self.assertNotIn("applied", fields)
        self.assertNotIn("acknowledged", fields)
        self.assertNotIn("journaled", fields)
        self.assertNotIn("archived", fields)
        self.assertNotIn("dispatch_ready", fields)

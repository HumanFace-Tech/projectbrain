"""Offline tests for the advertised model catalog adapter.

Every case runs a fake executable from a temporary directory. No test invokes
a real OpenCode installation, contacts a provider, or queries a model.
"""

from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from projectbrain.model_catalog import (
    DEFAULT_EXECUTABLE,
    MAX_MODEL_ID_LENGTH,
    REASON_AVAILABLE,
    REASON_CANCELLED,
    REASON_EMPTY,
    REASON_FAILED,
    REASON_LAUNCH,
    REASON_MALFORMED,
    REASON_MISSING,
    REASON_TIMEOUT,
    REASON_TOO_LARGE,
    advertised_models,
    is_valid_model_id,
)


def process_state(pid: int) -> str | None:
    """Return the process state of `pid`, or None when the process is gone."""
    try:
        with open(f"/proc/{pid}/stat", encoding="utf-8") as handle:
            fields = handle.read().rsplit(") ", 1)[-1].split()
    except OSError:
        return None
    return fields[0] if fields else None


class CatalogCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.bin = self.base / "bin"
        self.bin.mkdir()
        self.record = self.base / "record.json"

    def fake_opencode(self, body: str, *, exit_code: int = 0, sleep: float = 0.0) -> Path:
        executable = self.bin / DEFAULT_EXECUTABLE
        executable.write_text(
            f"#!{sys.executable}\n"
            "import json, os, pathlib, sys, time\n"
            f"pathlib.Path({str(self.record)!r}).write_text("
            "json.dumps({'argv': sys.argv[1:], 'cwd': os.getcwd(),"
            " 'env_home': os.environ.get('HOME') or '',"
            " 'env_pb': os.environ.get('PB_TEST_MARKER') or '',"
            " 'pid': os.getpid()}))\n"
            f"time.sleep({sleep!r})\n"
            f"sys.stdout.write({body!r})\n"
            f"sys.exit({exit_code})\n",
            encoding="utf-8",
        )
        executable.chmod(executable.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        return executable

    def fake_with_descendant(self) -> Path:
        """A fake that leaves a descendant holding stdout after it exits."""
        executable = self.bin / DEFAULT_EXECUTABLE
        executable.write_text(
            f"#!{sys.executable}\n"
            "import json, os, pathlib, subprocess, sys\n"
            "child = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'])\n"
            f"pathlib.Path({str(self.record)!r}).write_text("
            "json.dumps({'pid': os.getpid(), 'child': child.pid}))\n"
            "sys.stdout.write('anthropic/claude-sonnet-4-5\\n')\n"
            "sys.stdout.flush()\n"
            "sys.exit(0)\n",
            encoding="utf-8",
        )
        executable.chmod(executable.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        return executable

    def fake_flooding(self) -> Path:
        """A fake that writes far past any sane cap and then keeps running."""
        executable = self.bin / DEFAULT_EXECUTABLE
        executable.write_text(
            f"#!{sys.executable}\n"
            "import json, os, pathlib, sys, time\n"
            f"pathlib.Path({str(self.record)!r}).write_text(json.dumps({{'pid': os.getpid()}}))\n"
            "for _ in range(256):\n"
            "    sys.stdout.write('a' * 4096)\n"
            "sys.stdout.flush()\n"
            "time.sleep(30)\n",
            encoding="utf-8",
        )
        executable.chmod(executable.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        return executable

    def catalog(self, **kwargs: object):
        with patch.dict(os.environ, {"PATH": str(self.bin), "PB_TEST_MARKER": "unit"}):
            return advertised_models(**kwargs)

    def wait_for_record(self, timeout: float = 5.0) -> dict:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.record.exists():
                return json.loads(self.record.read_text())
            time.sleep(0.01)
        self.fail("the fake executable never recorded its process")

    def cancel_when_recorded(self, cancel: threading.Event) -> None:
        def waiter() -> None:
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline and not self.record.exists():
                time.sleep(0.01)
            cancel.set()

        threading.Thread(target=waiter, name="pb-test-cancel", daemon=True).start()


class ValidCatalogTests(CatalogCase):
    def test_advertised_ids_are_exact_ordered_and_deduplicated(self) -> None:
        self.fake_opencode(
            "anthropic/claude-sonnet-4-5\n"
            "openai/gpt-4o\n"
            "anthropic/claude-sonnet-4-5\n"
            "openai/gpt-4o\n"
        )
        catalog = self.catalog()
        self.assertTrue(catalog.available)
        self.assertEqual(catalog.models, ("anthropic/claude-sonnet-4-5", "openai/gpt-4o"))
        self.assertEqual(catalog.reason, REASON_AVAILABLE)
        self.assertEqual(catalog.status, 0)
        self.assertFalse(catalog.empty)

    def test_only_the_models_subcommand_is_invoked_without_flags(self) -> None:
        self.fake_opencode("anthropic/claude-sonnet-4-5\n")
        self.catalog()
        recorded = json.loads(self.record.read_text())
        self.assertEqual(recorded["argv"], ["models"])
        self.assertNotIn("--refresh", recorded["argv"])

    def test_ids_keep_provider_and_model_spelling_verbatim(self) -> None:
        self.fake_opencode("OpenRouter/Anthropic/claude-3.5-sonnet\namazon-bedrock/titan\n")
        catalog = self.catalog()
        self.assertEqual(catalog.models, ("OpenRouter/Anthropic/claude-3.5-sonnet", "amazon-bedrock/titan"))

    def test_catalog_does_not_write_files_or_change_the_working_directory(self) -> None:
        self.fake_opencode("anthropic/claude-sonnet-4-5\n")
        workdir = self.base / "work"
        workdir.mkdir()
        home = self.base / "home"
        (home / ".config" / "opencode").mkdir(parents=True)
        native = home / ".config" / "opencode" / "opencode.json"
        native.write_text('{"model": "anthropic/claude-sonnet-4-5"}\n', encoding="utf-8")
        before = native.read_bytes()
        listing = sorted(str(path.relative_to(home)) for path in home.rglob("*"))
        original = Path.cwd()
        try:
            os.chdir(workdir)
            with patch.dict(os.environ, {"PATH": str(self.bin), "HOME": str(home)}):
                catalog = advertised_models()
        finally:
            os.chdir(original)
        self.assertTrue(catalog.available)
        self.assertEqual(native.read_bytes(), before)
        self.assertEqual(sorted(str(path.relative_to(home)) for path in home.rglob("*")), listing)
        recorded = json.loads(self.record.read_text())
        self.assertEqual(Path(recorded["cwd"]).resolve(), workdir.resolve())


class UnavailableCatalogTests(CatalogCase):
    def test_missing_executable_is_unavailable(self) -> None:
        with patch.dict(os.environ, {"PATH": str(self.base / "empty")}):
            catalog = advertised_models()
        self.assertFalse(catalog.available)
        self.assertEqual(catalog.models, ())
        self.assertEqual(catalog.reason, REASON_MISSING)
        self.assertIsNone(catalog.status)

    def test_empty_output_is_unavailable(self) -> None:
        self.fake_opencode("")
        catalog = self.catalog()
        self.assertFalse(catalog.available)
        self.assertEqual(catalog.reason, REASON_EMPTY)

    def test_whitespace_only_output_is_unavailable(self) -> None:
        self.fake_opencode("   \n\t\n")
        catalog = self.catalog()
        self.assertFalse(catalog.available)
        self.assertEqual(catalog.reason, REASON_EMPTY)

    def test_malformed_output_is_unavailable(self) -> None:
        self.fake_opencode("not-a-model\nprovider without slash\n/leading-slash\n")
        catalog = self.catalog()
        self.assertFalse(catalog.available)
        self.assertEqual(catalog.reason, REASON_MALFORMED)

    def test_nonzero_exit_is_unavailable_and_keeps_the_status(self) -> None:
        self.fake_opencode("", exit_code=3)
        catalog = self.catalog()
        self.assertFalse(catalog.available)
        self.assertEqual(catalog.reason, REASON_FAILED)
        self.assertEqual(catalog.status, 3)

    def test_timeout_is_unavailable_and_bounded(self) -> None:
        self.fake_opencode("anthropic/claude-sonnet-4-5\n", sleep=30)
        started = time.monotonic()
        catalog = self.catalog(timeout=0.5)
        elapsed = time.monotonic() - started
        self.assertFalse(catalog.available)
        self.assertEqual(catalog.reason, REASON_TIMEOUT)
        self.assertLess(elapsed, 20)

    def test_launch_failure_is_unavailable(self) -> None:
        catalog = self.catalog(executable=str(self.base / "does-not-exist"))
        self.assertFalse(catalog.available)
        self.assertEqual(catalog.reason, REASON_MISSING)

    def test_unreadable_executable_is_unavailable(self) -> None:
        executable = self.bin / DEFAULT_EXECUTABLE
        executable.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        executable.chmod(0o644)
        catalog = self.catalog()
        self.assertFalse(catalog.available)
        self.assertIn(catalog.reason, {REASON_MISSING, REASON_LAUNCH})

    def test_oversized_output_is_unavailable(self) -> None:
        self.fake_opencode("anthropic/claude-sonnet-4-5\n")
        catalog = self.catalog(max_output_bytes=8)
        self.assertFalse(catalog.available)
        self.assertEqual(catalog.reason, REASON_TOO_LARGE)

    def test_too_many_models_is_unavailable(self) -> None:
        self.fake_opencode("provider/one\nprovider/two\nprovider/three\n")
        catalog = self.catalog(max_models=2)
        self.assertFalse(catalog.available)
        self.assertEqual(catalog.reason, REASON_TOO_LARGE)


class SafeIdentifierTests(CatalogCase):
    def test_malformed_identifiers_are_rejected(self) -> None:
        rejected = [
            "",
            "provider",
            "/model",
            "provider/",
            "provider/model name",
            "provider/model;rm -rf /",
            "provider/model$(id)",
            "provider/model`id`",
            "provider/\nmodel",
            "-provider/model",
            "provider/model | tee",
            "a" * (MAX_MODEL_ID_LENGTH + 1) + "/model",
        ]
        for value in rejected:
            with self.subTest(value=value):
                self.assertFalse(is_valid_model_id(value))

    def test_control_characters_are_rejected(self) -> None:
        for value in ("provider/mo\x1bdel", "provider/mo\x07del", "provider/mo\x00del", "provider/model "):
            with self.subTest(value=value):
                self.assertFalse(is_valid_model_id(value))

    def test_plain_identifiers_are_accepted(self) -> None:
        for value in ("anthropic/claude-sonnet-4-5", "openai/gpt-4o", "openrouter/anthropic/claude-3.5-sonnet"):
            with self.subTest(value=value):
                self.assertTrue(is_valid_model_id(value))

    def test_control_characters_in_output_never_reach_the_catalog(self) -> None:
        self.fake_opencode(
            "provider/mo\x1b[31mdel\n"
            "anthropic/claude-sonnet-4-5\n"
            "provider/\x07bell\n"
        )
        catalog = self.catalog()
        self.assertTrue(catalog.available)
        self.assertEqual(catalog.models, ("anthropic/claude-sonnet-4-5",))
        for model in catalog.models:
            self.assertTrue(all(ord(char) >= 32 for char in model))

    def test_reason_strings_never_contain_subprocess_output(self) -> None:
        self.fake_opencode("secret-token-value\n", exit_code=1)
        catalog = self.catalog()
        self.assertFalse(catalog.available)
        self.assertNotIn("secret-token-value", catalog.reason)
        self.assertEqual(catalog.reason, REASON_FAILED)

    def test_reasons_use_a_fixed_vocabulary(self) -> None:
        from projectbrain.model_catalog import REASONS

        self.assertEqual(
            REASONS,
            {
                REASON_AVAILABLE,
                REASON_MISSING,
                REASON_LAUNCH,
                REASON_FAILED,
                REASON_EMPTY,
                REASON_MALFORMED,
                REASON_TIMEOUT,
                REASON_TOO_LARGE,
                REASON_CANCELLED,
            },
        )
        for reason in REASONS:
            with self.subTest(reason=reason):
                self.assertTrue(reason)
                self.assertTrue(all(ord(char) >= 32 for char in reason))
                self.assertNotIn("\n", reason)


class ProcessLifecycleTests(CatalogCase):
    """The read must not wait on a descendant and must clean up its group."""

    def test_descendant_holding_stdout_does_not_block_the_read(self) -> None:
        self.fake_with_descendant()
        started = time.monotonic()
        catalog = self.catalog(timeout=10)
        elapsed = time.monotonic() - started
        self.assertTrue(catalog.available)
        self.assertEqual(catalog.models, ("anthropic/claude-sonnet-4-5",))
        self.assertLess(elapsed, 5)
        record = self.wait_for_record()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            state = process_state(record["child"])
            if state in (None, "X", "Z"):
                break
            time.sleep(0.01)
        self.assertIn(process_state(record["child"]), (None, "X", "Z"))

    def test_unsupported_nonblocking_pipe_leaves_catalog_unavailable(self) -> None:
        self.fake_opencode("provider/model\n")
        with patch("os.set_blocking", side_effect=OSError):
            catalog = self.catalog()
        self.assertFalse(catalog.available)
        self.assertEqual(catalog.reason, REASON_LAUNCH)

    def test_unsupported_selector_leaves_catalog_unavailable(self) -> None:
        self.fake_opencode("provider/model\n")
        with patch("selectors.DefaultSelector.register", side_effect=OSError):
            catalog = self.catalog()
        self.assertFalse(catalog.available)
        self.assertEqual(catalog.reason, REASON_LAUNCH)

    def test_eof_before_exit_still_respects_deadline(self) -> None:
        executable = self.fake_opencode("")
        executable.write_text(
            f"#!{sys.executable}\nimport os, time\nos.close(1)\ntime.sleep(30)\n",
            encoding="utf-8",
        )
        started = time.monotonic()
        self.assertEqual(self.catalog(timeout=0.5).reason, REASON_TIMEOUT)
        self.assertLess(time.monotonic() - started, 3)

    def test_success_signals_group_before_reaping_leader(self) -> None:
        self.fake_opencode("provider/model\n")
        signal_group = os.killpg

        def assert_owned_and_signal(pid: int, sig: int) -> None:
            self.assertIsNotNone(os.waitid(os.P_PID, pid, os.WEXITED | os.WNOWAIT | os.WNOHANG))
            signal_group(pid, sig)

        with patch("os.killpg", side_effect=assert_owned_and_signal) as kill_group:
            self.assertTrue(self.catalog().available)
        kill_group.assert_called_once()

    def test_cancelled_read_kills_and_reaps_the_child(self) -> None:
        self.fake_opencode("anthropic/claude-sonnet-4-5\n", sleep=30)
        cancel = threading.Event()
        self.cancel_when_recorded(cancel)
        catalog = self.catalog(timeout=30, cancel=cancel)
        self.assertFalse(catalog.available)
        self.assertEqual(catalog.reason, REASON_CANCELLED)
        record = self.wait_for_record()
        self.assertIsNone(process_state(record["pid"]))

    def test_cancelled_read_before_launch_never_starts_the_child(self) -> None:
        self.fake_opencode("anthropic/claude-sonnet-4-5\n")
        cancel = threading.Event()
        cancel.set()
        catalog = self.catalog(cancel=cancel)
        self.assertFalse(catalog.available)
        self.assertEqual(catalog.reason, REASON_CANCELLED)
        self.assertFalse(self.record.exists())


class CatalogLimitTests(CatalogCase):
    def test_byte_cap_stops_a_flooding_writer(self) -> None:
        self.fake_flooding()
        started = time.monotonic()
        catalog = self.catalog(timeout=30, max_output_bytes=1024)
        elapsed = time.monotonic() - started
        self.assertFalse(catalog.available)
        self.assertEqual(catalog.reason, REASON_TOO_LARGE)
        self.assertLess(elapsed, 10)
        record = self.wait_for_record()
        self.assertIsNone(process_state(record["pid"]))

    def test_output_at_the_byte_cap_is_accepted(self) -> None:
        body = "anthropic/claude-sonnet-4-5\n"
        self.fake_opencode(body)
        catalog = self.catalog(max_output_bytes=len(body.encode()))
        self.assertTrue(catalog.available)
        self.assertEqual(catalog.models, ("anthropic/claude-sonnet-4-5",))


class CatalogParsingTests(CatalogCase):
    def test_control_separators_are_filtered_instead_of_accepted(self) -> None:
        self.fake_opencode(
            "provider/\x1bmodel\n"
            "provider\x00/model\n"
            "provider/model\x1b\n"
            "provider/model\u2028extra\n"
            "anthropic/claude-sonnet-4-5\n"
        )
        catalog = self.catalog()
        self.assertTrue(catalog.available)
        self.assertEqual(catalog.models, ("anthropic/claude-sonnet-4-5",))
        self.assertEqual(catalog.filtered, 4)

    def test_only_lf_separates_records_and_one_terminal_cr_is_removed(self) -> None:
        self.fake_opencode("anthropic/claude-sonnet-4-5\r\nopenai/gpt-4o\r\r\n")
        catalog = self.catalog()
        self.assertEqual(catalog.models, ("anthropic/claude-sonnet-4-5",))
        self.assertEqual(catalog.filtered, 1)

    def test_padded_identifiers_are_filtered(self) -> None:
        self.fake_opencode(" anthropic/claude-sonnet-4-5 \nopenai/gpt-4o\n")
        catalog = self.catalog()
        self.assertEqual(catalog.models, ("openai/gpt-4o",))
        self.assertEqual(catalog.filtered, 1)

    def test_leading_at_and_tilde_segments_are_accepted(self) -> None:
        self.fake_opencode("@ai-sdk/openai/gpt-4o\n~local/model\n")
        catalog = self.catalog()
        self.assertTrue(catalog.available)
        self.assertEqual(catalog.models, ("@ai-sdk/openai/gpt-4o", "~local/model"))

    def test_filtered_count_reports_only_malformed_lines(self) -> None:
        self.fake_opencode(
            "anthropic/claude-sonnet-4-5\n"
            "anthropic/claude-sonnet-4-5\n"
            "\n"
            "not-a-model\n"
        )
        catalog = self.catalog()
        self.assertTrue(catalog.available)
        self.assertEqual(catalog.models, ("anthropic/claude-sonnet-4-5",))
        self.assertEqual(catalog.filtered, 1)


if __name__ == "__main__":
    unittest.main()

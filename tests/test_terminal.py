"""Tests for the terminal styling helpers in projectbrain.terminal."""

from __future__ import annotations

import io
import os
import unittest
from unittest.mock import patch

from projectbrain import terminal


class FakeStream:
    def __init__(self, tty: bool) -> None:
        self.tty = tty

    def isatty(self) -> bool:
        return self.tty


class ColorEnabledTests(unittest.TestCase):
    def test_no_color_wins_over_force_and_tty(self) -> None:
        environment = {
            "NO_COLOR": "1",
            "FORCE_COLOR": "1",
            "CLICOLOR_FORCE": "1",
        }
        with patch.dict(os.environ, environment, clear=True):
            self.assertFalse(terminal.color_enabled(FakeStream(True)))

    def test_force_color_enables_colour_on_non_tty(self) -> None:
        with patch.dict(os.environ, {"FORCE_COLOR": "1"}, clear=True):
            self.assertTrue(terminal.color_enabled(FakeStream(False)))

    def test_clicolor_force_enables_colour_on_non_tty(self) -> None:
        with patch.dict(os.environ, {"CLICOLOR_FORCE": "1"}, clear=True):
            self.assertTrue(terminal.color_enabled(FakeStream(False)))

    def test_empty_no_color_does_not_disable_colour(self) -> None:
        environment = {"NO_COLOR": "", "FORCE_COLOR": "1"}
        with patch.dict(os.environ, environment, clear=True):
            self.assertTrue(terminal.color_enabled(FakeStream(False)))

    def test_force_color_zero_disables_colour(self) -> None:
        environment = {"FORCE_COLOR": "0", "CLICOLOR_FORCE": "1"}
        with patch.dict(os.environ, environment, clear=True):
            self.assertFalse(terminal.color_enabled(FakeStream(True)))

    def test_clicolor_force_zero_disables_colour(self) -> None:
        with patch.dict(os.environ, {"CLICOLOR_FORCE": "0"}, clear=True):
            self.assertFalse(terminal.color_enabled(FakeStream(True)))

    def test_force_color_wins_over_clicolor_force(self) -> None:
        environment = {"FORCE_COLOR": "1", "CLICOLOR_FORCE": "0"}
        with patch.dict(os.environ, environment, clear=True):
            self.assertTrue(terminal.color_enabled(FakeStream(False)))

    def test_cleared_environment_follows_stream_isatty(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            for tty in (True, False):
                with self.subTest(tty=tty):
                    self.assertIs(
                        terminal.color_enabled(FakeStream(tty)), tty
                    )

    def test_cleared_environment_stream_without_isatty_is_off(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(terminal.color_enabled(object()))

    def test_cleared_environment_closed_stream_is_off(self) -> None:
        stream = io.StringIO()
        stream.close()
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(ValueError):
                stream.isatty()
            self.assertFalse(terminal.color_enabled(stream))

    def test_cleared_environment_uses_stdout_when_stream_is_none(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            for tty in (True, False):
                with (
                    self.subTest(tty=tty),
                    patch.object(
                        terminal.sys.stdout, "isatty", return_value=tty
                    ),
                ):
                    self.assertIs(terminal.color_enabled(), tty)


class PaintTests(unittest.TestCase):
    def test_no_styles_returns_text_unchanged(self) -> None:
        with patch.dict(os.environ, {"FORCE_COLOR": "1"}, clear=True):
            self.assertEqual(terminal.paint("text"), "text")

    def test_disabled_colour_returns_text_unchanged(self) -> None:
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(
                terminal.paint("text", stream=FakeStream(False)), "text"
            )
        with patch.dict(os.environ, {"FORCE_COLOR": "0"}, clear=True):
            self.assertEqual(terminal.paint("text", "bold"), "text")

    def test_single_known_style(self) -> None:
        with patch.dict(os.environ, {"FORCE_COLOR": "1"}, clear=True):
            self.assertEqual(
                terminal.paint("text", "bold"),
                f"{terminal.CODES['bold']}text{terminal.RESET}",
            )

    def test_multiple_styles_are_joined_in_order_with_one_reset(self) -> None:
        with patch.dict(os.environ, {"FORCE_COLOR": "1"}, clear=True):
            result = terminal.paint("text", "bold", "red", "unknown", "green")
        expected = (
            f"{terminal.CODES['bold']}"
            f"{terminal.CODES['red']}"
            f"{terminal.CODES['green']}"
            f"text{terminal.RESET}"
        )
        self.assertEqual(result, expected)
        self.assertEqual(result.count(terminal.RESET), 1)

    def test_unknown_styles_are_ignored(self) -> None:
        with patch.dict(os.environ, {"FORCE_COLOR": "1"}, clear=True):
            for styles in (("unknown",), ("unknown", "also-unknown")):
                with self.subTest(styles=styles):
                    self.assertEqual(terminal.paint("text", *styles), "text")


if __name__ == "__main__":
    unittest.main()

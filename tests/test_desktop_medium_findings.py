from __future__ import annotations

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QSizePolicy

from pomodorough.localization import Strings
from pomodorough.network_screen import NetworkScreen
from pomodorough.timer_view import ClockWidget
from pomodorough.ui_views import MainWindowViewMixin

NO_FIXED_MAX = 16777215


class InviteGrowableTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def test_fields_have_no_fixed_maximum(self) -> None:
        screen = NetworkScreen(Strings("en"), "iroh")
        self.assertEqual(screen.invite_input.maximumHeight(), NO_FIXED_MAX)
        self.assertEqual(screen.invite_output.maximumHeight(), NO_FIXED_MAX)

    def test_fields_expand_vertically(self) -> None:
        screen = NetworkScreen(Strings("en"), "iroh")
        for field in (screen.invite_input, screen.invite_output):
            with self.subTest(field=field.accessibleName()):
                self.assertEqual(
                    field.sizePolicy().verticalPolicy(),
                    QSizePolicy.Policy.Expanding,
                )

    def test_minimum_derives_from_font_metrics(self) -> None:
        screen = NetworkScreen(Strings("en"), "iroh")
        for field in (screen.invite_input, screen.invite_output):
            with self.subTest(field=field.accessibleName()):
                self.assertGreaterEqual(
                    field.minimumHeight(), field.fontMetrics().lineSpacing()
                )

    def test_long_ticket_round_trips(self) -> None:
        screen = NetworkScreen(Strings("en"), "iroh")
        ticket = "TICKET-" + "x" * 2000
        screen.invite_input.setPlainText(ticket)
        screen.invite_output.setPlainText(ticket)
        self.assertEqual(screen.invite_input.toPlainText(), ticket)
        self.assertEqual(screen.invite_output.toPlainText(), ticket)


class ClockFocusTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def test_clock_is_keyboard_focusable(self) -> None:
        widget = ClockWidget(Strings("en"))
        self.assertEqual(widget.focusPolicy(), Qt.FocusPolicy.StrongFocus)

    def test_clock_keeps_accessible_identity(self) -> None:
        widget = ClockWidget(Strings("en"))
        self.assertTrue(widget.accessibleName())
        widget.set_state("25:00", "Focus", "Idle", 0.0)
        self.assertIn("25:00", widget.accessibleDescription())


class DisabledButtonPaletteTests(unittest.TestCase):
    def test_disabled_rule_exists_and_differs_from_enabled(self) -> None:
        sheet = MainWindowViewMixin._stylesheet()
        self.assertIn("QPushButton:disabled", sheet)
        enabled = [
            line
            for line in sheet.splitlines()
            if line.strip().startswith("QPushButton {")
        ]
        disabled = [
            line for line in sheet.splitlines() if "QPushButton:disabled" in line
        ]
        self.assertTrue(enabled)
        self.assertTrue(disabled)
        self.assertNotEqual(enabled[0], disabled[0])

    def test_disabled_uses_contrast_safe_roles(self) -> None:
        sheet = MainWindowViewMixin._stylesheet()
        disabled = "\n".join(line for line in sheet.splitlines() if ":disabled" in line)
        self.assertIn("color: palette(window-text)", disabled)
        self.assertIn("background: palette(midlight)", disabled)
        self.assertNotIn("color: palette(mid)", disabled)

    def test_primary_disabled_override_present(self) -> None:
        sheet = MainWindowViewMixin._stylesheet()
        self.assertIn("QPushButton#primaryButton:disabled", sheet)


if __name__ == "__main__":
    unittest.main()

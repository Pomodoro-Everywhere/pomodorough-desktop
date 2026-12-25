from __future__ import annotations

import io
import os
import unittest
from contextlib import redirect_stderr

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from pomodorough import app as app_module
from pomodorough.localization import Strings
from pomodorough.settings_screen import SettingsScreen
from pomodorough.timer_state import build_timer_render_state

FOCUS_MS = 25 * 60_000


def _valid_settings() -> dict:
    return {
        "durations": {"focus": 25, "short_break": 5, "long_break": 15},
        "durationsMs": {
            "focus": 25 * 60_000,
            "short_break": 5 * 60_000,
            "long_break": 15 * 60_000,
        },
        "autoStartBreaks": False,
    }


class TimerDurationFallbackTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self) -> None:
        self.strings = Strings("en")

    def test_build_tolerates_missing_durations(self) -> None:
        screen = SettingsScreen(self.strings, {})
        self.assertEqual(screen.duration_spins["focus"].value(), 25)
        self.assertEqual(screen.duration_spins["short_break"].value(), 5)
        self.assertEqual(screen.duration_spins["long_break"].value(), 15)

    def test_build_tolerates_corrupt_duration_values(self) -> None:
        settings = {
            "durations": {
                "focus": "bogus",
                "short_break": True,
                "long_break": 999,
            },
            "autoStartBreaks": False,
        }
        screen = SettingsScreen(self.strings, settings)
        self.assertEqual(screen.duration_spins["focus"].value(), 25)
        self.assertEqual(screen.duration_spins["short_break"].value(), 5)
        self.assertEqual(screen.duration_spins["long_break"].value(), 15)

    def test_refresh_tolerates_corrupt_settings(self) -> None:
        screen = SettingsScreen(self.strings, _valid_settings())
        screen.refresh_duration_spins({"durations": {"focus": None}})
        self.assertEqual(screen.duration_spins["focus"].value(), 25)
        self.assertEqual(screen.duration_spins["short_break"].value(), 5)

    def test_presentation_tolerates_missing_durations_ms(self) -> None:
        state = build_timer_render_state(
            {"status": "idle", "phase": "focus"},
            selected_phase="focus",
            settings={},
            now_ms=1_000,
        )
        self.assertEqual(state.planned, FOCUS_MS)
        self.assertEqual(state.remaining, FOCUS_MS - state.elapsed)

    def test_presentation_tolerates_corrupt_planned_duration(self) -> None:
        for planned in (None, "bogus", True, -5, 0):
            with self.subTest(planned=planned):
                state = build_timer_render_state(
                    {
                        "status": "idle",
                        "phase": "focus",
                        "plannedDurationMs": planned,
                    },
                    selected_phase="focus",
                    settings=_valid_settings(),
                    now_ms=1_000,
                )
                self.assertEqual(state.planned, FOCUS_MS)

    def test_presentation_tolerates_unknown_phase(self) -> None:
        state = build_timer_render_state(
            {"status": "idle", "phase": "focus"},
            selected_phase="bogus",
            settings=_valid_settings(),
            now_ms=1_000,
        )
        self.assertEqual(state.planned, FOCUS_MS)


class SecondInstanceMessageTests(unittest.TestCase):
    def test_report_returns_nonzero_and_prints_message(self) -> None:
        buffer = io.StringIO()
        with redirect_stderr(buffer):
            result = app_module._report_second_instance()
        self.assertEqual(result, app_module.SECOND_INSTANCE_EXIT_CODE)
        self.assertNotEqual(result, 0)
        self.assertIn(app_module.SECOND_INSTANCE_MESSAGE, buffer.getvalue())


if __name__ == "__main__":
    unittest.main()

"""Tests for Mountains (history.landscape.v1, DST spans, canvas, drill-down, Today strip)."""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone, tzinfo
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import QIcon, QKeyEvent, QMouseEvent
from PySide6.QtWidgets import QApplication, QSystemTrayIcon

from pomodorough.dial_spec import FOCUS, SHORT_BREAK
from pomodorough.landscape import build_spans, step_anchor
from pomodorough.localization import Strings
from pomodorough.mountains_screen import MountainsScreen
from pomodorough.shared_core import SharedCore, history_landscape_v1
from pomodorough.storage import Store
from pomodorough.ui import MainWindow
from test_ui import FakeCloud, MemorySecretStore

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "today-v1.json"


def _focus_row(
    row_id: str,
    started_at: str | None,
    ended_at: str,
    elapsed_ms: int,
    *,
    task_id: str | None = None,
    start_estimated: bool = False,
) -> dict[str, object]:
    row: dict[str, object] = {
        "id": row_id,
        "timerId": row_id,
        "phase": "focus",
        "status": "completed",
        "plannedDurationMs": max(elapsed_ms, 60_000),
        "elapsedMs": elapsed_ms,
        "completedAt": ended_at,
        "endedAt": ended_at,
    }
    if started_at is not None:
        row["startedAt"] = started_at
    if task_id is not None:
        row["taskId"] = task_id
    if start_estimated:
        row["startEstimated"] = True
    return row


class _UsEasternFallback(tzinfo):
    """Pure-Python US Eastern DST fallback for Windows CI without tzdata."""

    @staticmethod
    def _nth_sunday(year: int, month: int, n: int) -> date:
        first = date(year, month, 1)
        offset = (6 - first.weekday()) % 7
        return date(year, month, 1 + offset + 7 * (n - 1))

    def dst(self, dt: datetime | None) -> timedelta:
        if dt is None:
            return timedelta(0)
        start = datetime.combine(self._nth_sunday(dt.year, 3, 2), datetime.min.time()).replace(hour=2)
        end = datetime.combine(self._nth_sunday(dt.year, 11, 1), datetime.min.time()).replace(hour=2)
        naive = dt.replace(tzinfo=None)
        return timedelta(hours=1) if start <= naive < end else timedelta(0)

    def utcoffset(self, dt: datetime | None) -> timedelta:
        return timedelta(hours=-5) + self.dst(dt)

    def tzname(self, dt: datetime | None) -> str:
        return "EDT" if self.dst(dt) else "EST"


def _ny_tz() -> tzinfo:
    try:
        return ZoneInfo("America/New_York")
    except ZoneInfoNotFoundError:
        return _UsEasternFallback()


class LandscapeCoreContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.core = SharedCore()

    def test_pinned_landscape_fixture_cases_match_shared_core(self) -> None:
        from pomodorough.shared_core import SharedCoreOperationError

        data = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
        cases = [
            case
            for case in data["cases"]
            if case.get("operation") == "history.landscape.v1"
        ]
        self.assertGreaterEqual(len(cases), 4)
        for case in cases:
            with self.subTest(case=case["name"]):
                if "error" in case:
                    with self.assertRaises(SharedCoreOperationError):
                        history_landscape_v1(
                            self.core,
                            spans=case["input"]["spans"],
                            history=case["input"]["history"],
                        )
                    continue
                result = history_landscape_v1(
                    self.core,
                    spans=case["input"]["spans"],
                    history=case["input"]["history"],
                )
                expected = case["output"]
                self.assertEqual(result.window_start, expected["window"]["start"])
                self.assertEqual(result.window_end, expected["window"]["end"])
                self.assertEqual(
                    [list(p) for p in result.near], expected["near"]
                )
                self.assertEqual(
                    [list(p) for p in result.far], expected["far"]
                )
                self.assertEqual(list(result.peaks), expected["peaks"])

    def test_dst_spring_forward_and_fall_back_days_accepted_by_core(self) -> None:
        ny = _ny_tz()
        spring = build_spans("day", date(2026, 3, 8), tz=ny)
        fall = build_spans("day", date(2026, 11, 1), tz=ny)
        spring_hours = (
            datetime.fromisoformat(spring[0].end)
            - datetime.fromisoformat(spring[0].start)
        ).total_seconds() / 3600
        fall_hours = (
            datetime.fromisoformat(fall[0].end)
            - datetime.fromisoformat(fall[0].start)
        ).total_seconds() / 3600
        self.assertEqual(spring_hours, 23.0)
        self.assertEqual(fall_hours, 25.0)
        for spans in (spring, fall):
            result = history_landscape_v1(
                self.core, spans=[s.to_core() for s in spans], history=[]
            )
            self.assertEqual(result.peaks, ())
            self.assertGreaterEqual(len(result.near), 2)

    def test_all_range_modes_produce_valid_core_spans(self) -> None:
        utc = timezone.utc
        expected_counts = {
            "day": 1,
            "week": 7,
            "month": 31,
            "quarter": 13,
            "year": 12,
        }
        anchor = date(2026, 12, 23)
        for mode, count in expected_counts.items():
            with self.subTest(mode=mode):
                spans = build_spans(mode, anchor, tz=utc)
                self.assertEqual(len(spans), count)
                self.assertTrue(1 <= len(spans) <= 62)
                result = history_landscape_v1(
                    self.core,
                    spans=[s.to_core() for s in spans],
                    history=[],
                )
                self.assertGreaterEqual(len(result.near), 2)
                self.assertGreaterEqual(len(result.far), 2)

        feb_non_leap = build_spans("month", date(2026, 2, 10), tz=utc)
        feb_leap = build_spans("month", date(2028, 2, 10), tz=utc)
        self.assertEqual(len(feb_non_leap), 28)
        self.assertEqual(len(feb_leap), 29)
        self.assertEqual(step_anchor("month", date(2026, 12, 23), 1), date(2027, 1, 1))
        self.assertEqual(step_anchor("year", date(2026, 12, 23), -1), date(2025, 1, 1))


class MountainsScreenTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])
        cls.core = SharedCore()

    def _provider(self, spans, history):
        return history_landscape_v1(self.core, spans=spans, history=history)

    def _screen(self, anchor: date = date(2026, 12, 23)) -> MountainsScreen:
        screen = MountainsScreen(
            Strings("en"),
            landscape_provider=self._provider,
            anchor_date=anchor,
            tz=timezone.utc,
        )
        screen.resize(780, 560)
        screen.show()
        self.app.processEvents()
        return screen

    def test_empty_day_is_flat_land_with_no_streaks_or_goals(self) -> None:
        screen = self._screen()
        try:
            screen.render([], {})
            self.app.processEvents()
            self.assertEqual(screen.peak_list.count(), 0)
            self.assertEqual(screen.detail_title.text(), "Flat land")
            self.assertTrue(screen.drill_button.isHidden())
            text = (screen.detail_title.text() + " " + screen.detail_meta.text()).lower()
            for forbidden in ("streak", "goal", "missed", "fail"):
                self.assertNotIn(forbidden, text)
        finally:
            screen.close()

    def test_day_peaks_handle_missing_or_estimated_start_and_keyboard_nav(self) -> None:
        screen = self._screen()
        try:
            known = {
                "t1": {"id": "t1", "title": "Taxes 2026"},
                "t2": {"id": "t2", "title": "Review PR"},
            }
            history = [
                _focus_row(
                    "h1",
                    "2026-12-23T09:00:00Z",
                    "2026-12-23T09:25:00Z",
                    25 * 60_000,
                    task_id="t1",
                ),
                _focus_row(
                    "h2",
                    None,
                    "2026-12-23T11:30:00Z",
                    40 * 60_000,
                    task_id="t2",
                ),
                _focus_row(
                    "h3",
                    "2026-12-23T14:00:00Z",
                    "2026-12-23T14:30:00Z",
                    30 * 60_000,
                    task_id="t1",
                    start_estimated=True,
                ),
            ]
            screen.render(history, known)
            self.app.processEvents()

            self.assertEqual(screen.peak_list.count(), 3)
            self.assertEqual(screen.canvas.selected_peak(), 2)
            # Estimated start shows ONLY end time, never inventing a start range.
            self.assertIn("Ended 14:30", screen.detail_meta.text())
            self.assertNotIn("14:00", screen.detail_meta.text())

            left = QKeyEvent(
                QKeyEvent.Type.KeyPress,
                Qt.Key.Key_Left,
                Qt.KeyboardModifier.NoModifier,
            )
            screen.canvas.keyPressEvent(left)
            self.assertEqual(screen.canvas.selected_peak(), 1)
            self.assertEqual(screen.peak_list.currentRow(), 1)
            self.assertEqual(screen.detail_title.text(), "Review PR")
            # Missing startedAt also shows ONLY end time.
            self.assertIn("Ended 11:30", screen.detail_meta.text())

            screen.canvas.keyPressEvent(left)
            self.assertEqual(screen.canvas.selected_peak(), 0)
            self.assertEqual(screen.detail_title.text(), "Taxes 2026")
            self.assertIn("09:00–09:25", screen.detail_meta.text())
        finally:
            screen.close()

    def test_multi_span_click_and_enter_drill_down_through_ranges(self) -> None:
        screen = self._screen(anchor=date(2026, 12, 23))
        try:
            known = {"t1": {"id": "t1", "title": "Write report"}}
            history = [
                _focus_row(
                    "h-dec",
                    "2026-12-23T10:00:00Z",
                    "2026-12-23T10:50:00Z",
                    50 * 60_000,
                    task_id="t1",
                )
            ]
            screen.render(history, known)
            screen.set_mode("year")
            self.app.processEvents()

            self.assertEqual(screen.mode(), "year")
            self.assertEqual(screen.peak_list.count(), 1)
            self.assertEqual(screen.detail_title.text(), "December 2026")
            self.assertFalse(screen.drill_button.isHidden())

            # Pressing Enter on canvas drills Year -> Month.
            enter = QKeyEvent(
                QKeyEvent.Type.KeyPress,
                Qt.Key.Key_Return,
                Qt.KeyboardModifier.NoModifier,
            )
            screen.canvas.keyPressEvent(enter)
            self.assertEqual(screen.mode(), "month")
            self.assertEqual(screen.anchor(), date(2026, 12, 1))
            self.assertEqual(screen.peak_list.count(), 1)

            # Clicking selected peak on canvas drills Month -> Day.
            peak = screen._landscape.peaks[0]
            rect = screen.canvas._plot_rect()
            click_x = rect.left() + (int(peak["x"]) / 10_000.0) * rect.width()
            click_y = rect.center().y()
            press = QMouseEvent(
                QMouseEvent.Type.MouseButtonPress,
                QPointF(click_x, click_y),
                QPointF(click_x, click_y),
                Qt.MouseButton.LeftButton,
                Qt.MouseButton.LeftButton,
                Qt.KeyboardModifier.NoModifier,
            )
            screen.canvas.mousePressEvent(press)
            self.assertEqual(screen.mode(), "day")
            self.assertEqual(screen.anchor(), date(2026, 12, 23))
            self.assertEqual(screen.detail_title.text(), "Write report")
            self.assertTrue(screen.drill_button.isHidden())
        finally:
            screen.close()


class MountainsNavigationIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])

    def test_today_has_no_mountains_strip_and_header_tab_opens_mountains_with_theme(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "state.sqlite3", iroh_secret_store=MemorySecretStore())
            cloud = FakeCloud()
            with patch.object(QSystemTrayIcon, "isSystemTrayAvailable", return_value=False):
                window = MainWindow(store, cloud, QIcon())
            try:
                window.resize(960, 720)
                window.show()
                self.app.processEvents()

                # Mountains strip is no longer rendered on Today.
                self.assertFalse(hasattr(window, "today_landscape_strip"))
                self.assertFalse(hasattr(window.today_screen, "strip_button"))
                self.assertEqual(window.mountains_screen.canvas._theme, FOCUS)

                # Header navigation tab opens Mountains and renders its landscape.
                window.navigation.buttons[1].click()
                self.app.processEvents()
                self.assertEqual(window.page_stack.currentIndex(), 1)
                self.assertIs(window.page_stack.currentWidget(), window.mountains_screen)
                self.assertIsNotNone(window.mountains_screen.canvas._landscape)

                # Starting a short break shifts Mountains to the break theme.
                window._show_screen(0, sync=False)
                window._select_phase("short_break")
                window._issue("start")
                self.app.processEvents()
                self.assertEqual(window.mountains_screen.canvas._theme, SHORT_BREAK)
            finally:
                window.quitting = True
                window.shutdown()
                window.close()
                store.close()

    def test_default_local_tz_tracks_dst_transitions_across_dates(self) -> None:
        import os
        import time
        from pomodorough.landscape import _format_local_clock, build_spans

        if not hasattr(time, "tzset"):
            self.skipTest("tzset unavailable")
        previous = os.environ.get("TZ")
        os.environ["TZ"] = "America/New_York"
        time.tzset()
        try:
            spring = build_spans("day", date(2026, 3, 8))
            self.assertEqual((spring[0].start, spring[0].end), ("2026-03-08T05:00:00Z", "2026-03-09T04:00:00Z"))
            fall = build_spans("day", date(2026, 11, 1))
            self.assertEqual((fall[0].start, fall[0].end), ("2026-11-01T04:00:00Z", "2026-11-02T05:00:00Z"))
            self.assertEqual(_format_local_clock("2026-07-01T14:00:00Z"), "10:00")
        finally:
            if previous is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = previous
            time.tzset()


if __name__ == "__main__":
    unittest.main()

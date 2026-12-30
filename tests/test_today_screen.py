from __future__ import annotations

import io
import tempfile
import unittest
from pathlib import Path

from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import QApplication

from pomodorough.cli import main as cli_main
from pomodorough.core import task_from_title
from pomodorough.screen_navigation import DESTINATIONS, resolve_route
from pomodorough.storage import Store
from pomodorough.tui import build_lines
from test_real_breaks import _window


def _app() -> QApplication:
    return QApplication.instance() or QApplication([])


def _upsert(store: Store, title: str) -> dict[str, str]:
    task = task_from_title(title)
    store.queue_task_operation("upsert", task)
    return task


class TodayScreenTests(unittest.TestCase):
    def test_navigation_has_today_mountains_and_settings_and_maps_legacy_routes(self) -> None:
        self.assertEqual(DESTINATIONS, ("today", "mountains"))
        self.assertEqual(resolve_route("timer"), (0, False))
        self.assertEqual(resolve_route("tasks"), (0, False))
        self.assertEqual(resolve_route("history"), (1, False))
        self.assertEqual(resolve_route("arrivals"), (1, False))
        self.assertEqual(resolve_route("network"), (2, True))
        self.assertEqual(resolve_route(3), (2, True))

    def test_first_planned_task_is_visible_above_the_fold_at_390x844(self) -> None:
        app = _app()
        with tempfile.TemporaryDirectory() as tmp:
            with _window(Path(tmp)) as window:
                taxes = _upsert(window.store, "Taxes 2026")
                landlord = _upsert(window.store, "Reply to landlord")
                window._load_state()
                window.store.apply_day_plan_action(
                    {"type": "plan", "taskId": taxes["id"], "position": "first", "anchorTaskId": None},
                    tasks=window.tasks,
                )
                window.store.apply_day_plan_action(
                    {"type": "plan", "taskId": landlord["id"], "position": "last", "anchorTaskId": None},
                    tasks=window.tasks,
                )
                window.resize(390, 844)
                window.show()
                window._render()
                app.processEvents()

                first_row = window.today_screen.first_today_row()
                assert first_row is not None
                top_left = first_row.mapTo(window, QPoint(0, 0))
                row_bottom = top_left.y() + first_row.height()
                self.assertGreater(first_row.height(), 0)
                self.assertLessEqual(
                    row_bottom,
                    844,
                    f"First planned task bottom ({row_bottom}) exceeded 844px fold",
                )
                # Dial is also visible on screen.
                dial_top = window.clock.mapTo(window, QPoint(0, 0)).y()
                self.assertGreaterEqual(dial_top, 0)
                self.assertLess(dial_top + window.clock.height(), top_left.y())
                self.assertEqual(window.clock.width(), window.today_screen.clock_column.width())
                self.assertEqual(window.clock.height(), window.clock.width())

    def test_dial_height_sync_converges_across_scrollbar_threshold(self) -> None:
        app = _app()
        with tempfile.TemporaryDirectory() as tmp:
            with _window(Path(tmp)) as window:
                window.show()
                for height in range(600, 724, 4):
                    window.resize(395, height)
                    for _ in range(4):
                        app.processEvents()
                    self.assertLessEqual(window.clock.height(), window.today_screen.clock_column.width())
                    self.assertGreater(window.clock.height(), 0)
                self.assertEqual(window.clock.width(), window.today_screen.clock_column.width())
                self.assertEqual(window.clock.height(), window.clock.width())

    def test_wide_long_task_list_keeps_clock_controls_visible(self) -> None:
        app = _app()
        with tempfile.TemporaryDirectory() as tmp:
            with _window(Path(tmp)) as window:
                window.today_screen.day_column.setMinimumHeight(1400)
                window.resize(1100, 720)
                window.show()
                window._render()
                for _ in range(6):
                    app.processEvents()
                screen = window.today_screen
                for control in (screen.primary_button, screen.type_to_start_button):
                    self.assertFalse(control.visibleRegion().isEmpty())

    def test_buttons_beside_dial_in_landscape_and_below_in_portrait(
        self,
    ) -> None:
        app = _app()
        with tempfile.TemporaryDirectory() as tmp:
            with _window(Path(tmp)) as window:
                window.show()
                screen = window.today_screen
                # Landscape (width > height): buttons stack vertically beside dial.
                for width, height in ((800, 480), (1080, 760)):
                    window.resize(width, height)
                    for _ in range(4):
                        app.processEvents()
                    clock_pos = screen.clock.mapTo(window, QPoint(0, 0))
                    controls_pos = screen.controls_panel.mapTo(window, QPoint(0, 0))
                    self.assertGreaterEqual(
                        controls_pos.x(),
                        clock_pos.x() + screen.clock.width(),
                        f"Controls should sit beside dial in landscape {width}x{height}",
                    )
                    p_y = screen.primary_button.mapTo(window, QPoint(0, 0)).y()
                    s_y = screen.skip_button.mapTo(window, QPoint(0, 0)).y()
                    t_y = screen.type_to_start_button.mapTo(window, QPoint(0, 0)).y()
                    self.assertLess(p_y, s_y)
                    self.assertLess(s_y, t_y)

                # Portrait (width <= height, including 640x760 and 390x844): buttons below dial.
                for width, height in ((640, 760), (390, 844)):
                    window.resize(width, height)
                    for _ in range(4):
                        app.processEvents()
                    clock_pos = screen.clock.mapTo(window, QPoint(0, 0))
                    controls_pos = screen.controls_panel.mapTo(window, QPoint(0, 0))
                    self.assertGreaterEqual(
                        controls_pos.y(),
                        clock_pos.y() + screen.clock.height(),
                        f"Controls should sit below dial in portrait {width}x{height}",
                    )
                    if (width, height) == (640, 760):
                        self.assertGreaterEqual(screen.clock.width(), 460)

    def test_active_task_renders_inside_dial_with_no_below_dial_caption_or_strip(
        self,
    ) -> None:
        app = _app()
        with tempfile.TemporaryDirectory() as tmp:
            with _window(Path(tmp)) as window:
                task = _upsert(window.store, "Write quarterly report")
                window._load_state()
                window.resize(640, 760)
                window.show()
                window._render()
                app.processEvents()

                self.assertFalse(hasattr(window.today_screen, "clock_task"))
                self.assertFalse(hasattr(window.today_screen, "strip_button"))
                self.assertFalse(hasattr(window, "today_landscape_strip"))
                self.assertEqual(window.clock.task_text, "")

                window._start_board_task(task["id"])
                app.processEvents()
                self.assertEqual(window.clock.task_text, "Write quarterly report")
                self.assertIn("Write quarterly report", window.clock.accessibleDescription())

                window._issue("cancel")
                app.processEvents()
                # S5: idle focus dial keeps showing the selected active task.
                self.assertEqual(window.clock.task_text, "Write quarterly report")

                window.store.set_selected_task_id(None)
                window._load_state()
                window._render()
                app.processEvents()
                self.assertEqual(window.clock.task_text, "")

    def test_row_rest_vs_focus_actions_and_keyboard_reorder(self) -> None:
        app = _app()
        with tempfile.TemporaryDirectory() as tmp:
            with _window(Path(tmp)) as window:
                a = _upsert(window.store, "First task")
                b = _upsert(window.store, "Second task")
                window._load_state()
                window.store.apply_day_plan_action(
                    {"type": "plan", "taskId": a["id"], "position": "first", "anchorTaskId": None},
                    tasks=window.tasks,
                )
                window.store.apply_day_plan_action(
                    {"type": "plan", "taskId": b["id"], "position": "last", "anchorTaskId": None},
                    tasks=window.tasks,
                )
                window.store.apply_day_plan_action(
                    {"type": "estimate", "taskId": a["id"], "estimate": 3},
                    tasks=window.tasks,
                )
                window.resize(1080, 760)
                window.show()
                window._render()
                app.processEvents()

                row_a = window.today_screen.row_for_task(a["id"])
                assert row_a is not None
                # At rest: actions hidden, marks visible
                self.assertFalse(row_a.start_button.isVisible())
                self.assertFalse(row_a.plan_button.isVisible())
                self.assertTrue(row_a.marks.isVisible())

                # Selection reveals actions and hides marks
                row_a.set_selected(True)
                self.assertTrue(row_a.start_button.isVisible())
                self.assertTrue(row_a.plan_button.isVisible())
                self.assertTrue(row_a.done_button.isVisible())
                self.assertTrue(row_a.more_button.isVisible())
                self.assertFalse(row_a.marks.isVisible())

                # Keyboard Alt+Down moves First task below Second task via Core
                row_a.keyPressEvent(
                    QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_Down, Qt.KeyboardModifier.AltModifier)
                )
                plan = window.store.day_plan(window.tasks)
                self.assertEqual([r["taskId"] for r in plan.today], [b["id"], a["id"]])

                # Keyboard T moves it to Later
                row_a_after = window.today_screen.row_for_task(a["id"])
                assert row_a_after is not None
                row_a_after.keyPressEvent(
                    QKeyEvent(QKeyEvent.Type.KeyPress, Qt.Key.Key_T, Qt.KeyboardModifier.NoModifier)
                )
                plan_after = window.store.day_plan(window.tasks)
                self.assertEqual([r["taskId"] for r in plan_after.today], [b["id"]])
                self.assertEqual([r["taskId"] for r in plan_after.later], [a["id"]])

    def test_cli_and_tui_order_is_finished_now_today_later(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "store.db")
            try:
                planned = _upsert(store, "Taxes")
                later = _upsert(store, "Fix bike")
                tasks = [planned, later]
                store.apply_day_plan_action(
                    {"type": "plan", "taskId": planned["id"], "position": "first", "anchorTaskId": None},
                    tasks=tasks,
                )
                stdout = io.StringIO()
                stderr = io.StringIO()
                code = cli_main(("status",), store=store, stdout=stdout, stderr=stderr)
                self.assertEqual((code, stderr.getvalue()), (0, ""))
                text = stdout.getvalue()
                idx_now = text.index("Focus")
                idx_today = text.index("Today")
                idx_later = text.index("Later")
                self.assertLess(idx_now, idx_today)
                self.assertLess(idx_today, idx_later)

                tui_lines = "\n".join(
                    build_lines(
                        {
                            "phase": "focus",
                            "status": "idle",
                            "remaining": "25:00",
                            "progress": 0.0,
                            "taskTitle": "",
                            "historyResolutionPending": False,
                        },
                        [
                            {
                                "phase": "focus",
                                "status": "completed",
                                "taskTitle": "Inbox",
                                "plannedDurationMs": 1_500_000,
                                "elapsedMs": 1_500_000,
                            }
                        ],
                        80,
                        today_tasks=[{"title": "Taxes"}],
                        later_tasks=[{"title": "Fix bike"}],
                    )
                )
                self.assertLess(tui_lines.index("Inbox"), tui_lines.index("25:00"))
                self.assertLess(tui_lines.index("25:00"), tui_lines.index("Taxes"))
                self.assertLess(tui_lines.index("Taxes"), tui_lines.index("Fix bike"))
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()

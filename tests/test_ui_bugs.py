"""Regression tests for live-discovered Desktop UI bugs."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication, QSystemTrayIcon

from pomodorough.core import task_from_title
from pomodorough.localization import Strings
from pomodorough.shared_core import SharedCore
from pomodorough.storage import Store
from pomodorough.tasks_screen import TasksScreen
from pomodorough.timer_screen import TimerScreen
from pomodorough.ui import MainWindow
from test_ui import FakeCloud, MemorySecretStore


def _combo_task_ids(screen: TimerScreen) -> list[str | None]:
    return [screen.task_combo.itemData(i) for i in range(screen.task_combo.count())]


class DesktopUIBugsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.app = QApplication.instance() or QApplication([])
        cls.core = SharedCore()

    def test_task_table_disables_alternating_row_colors(self) -> None:
        view = TasksScreen(Strings("en"))
        try:
            self.assertFalse(view.task_table.alternatingRowColors())
            tasks = [
                {"id": "task-1", "title": "First"},
                {"id": "task-2", "title": "Second"},
                {"id": "task-3", "title": "Third"},
            ]
            view.render(tasks, [], mutations_enabled=True)
            view.task_table.setRowHidden(0, True)
            self.assertFalse(view.task_table.alternatingRowColors())
            self.assertEqual(view.task_table.item(1, 0).text(), "Second")
            self.assertEqual(view.task_table.item(2, 0).text(), "Third")
        finally:
            view.close()
            view.deleteLater()
            self.app.processEvents()

    def test_focus_task_selector_excludes_completed_tasks(self) -> None:
        screen = TimerScreen(Strings("en"), {})
        try:
            tasks = [
                {"id": "Task-Open", "title": "Open task"},
                {"id": "Task-Done", "title": "Done task"},
            ]
            screen.render_task_selector(
                {"phase": "focus", "status": "idle"},
                active=False,
                selected_phase="focus",
                settings={"selectedTaskId": None},
                tasks=tasks,
                known_tasks={t["id"]: t for t in tasks},
                mutations_enabled=True,
                completed_task_ids={"task-done"},
            )
            ids = _combo_task_ids(screen)
            self.assertIn("Task-Open", ids)
            self.assertNotIn("Task-Done", ids)
        finally:
            screen.close()
            screen.deleteLater()
            self.app.processEvents()

    def test_focus_task_selector_retains_selected_completed_task(self) -> None:
        screen = TimerScreen(Strings("en"), {})
        try:
            tasks = [
                {"id": "Task-Open", "title": "Open task"},
                {"id": "Task-Done", "title": "Done task"},
            ]
            screen.render_task_selector(
                {"phase": "focus", "status": "idle"},
                active=False,
                selected_phase="focus",
                settings={"selectedTaskId": "Task-Done"},
                tasks=tasks,
                known_tasks={t["id"]: t for t in tasks},
                mutations_enabled=True,
                completed_task_ids={"task-done"},
            )
            ids = _combo_task_ids(screen)
            self.assertIn("Task-Open", ids)
            self.assertIn("Task-Done", ids)
            self.assertEqual(screen.task_combo.currentData(), "Task-Done")
        finally:
            screen.close()
            screen.deleteLater()
            self.app.processEvents()

    def test_toggling_completion_refreshes_focus_task_selector(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(
                Path(tmp) / "state.sqlite3",
                shared_core=self.core,
                iroh_secret_store=MemorySecretStore(),
            )
            alpha = task_from_title("Alpha")
            beta = task_from_title("Beta")
            store.queue_task_operation("upsert", alpha, now_ms=1_000)
            store.queue_task_operation("upsert", beta, now_ms=2_000)
            cloud = FakeCloud(authenticated=False)
            with patch.object(
                QSystemTrayIcon, "isSystemTrayAvailable", return_value=False
            ):
                window = MainWindow(store, cloud, QIcon(), locale="en")
            window.tick_timer.stop()
            window.sync_timer.stop()
            try:
                self.assertIn(alpha["id"], _combo_task_ids(window.timer_screen))
                self.assertIn(beta["id"], _combo_task_ids(window.timer_screen))
                window.tasks_screen._toggle_done(alpha["id"])
                self.assertNotIn(alpha["id"], _combo_task_ids(window.timer_screen))
                self.assertIn(beta["id"], _combo_task_ids(window.timer_screen))
                window.tasks_screen._toggle_done(alpha["id"])
                self.assertIn(alpha["id"], _combo_task_ids(window.timer_screen))
            finally:
                window.quitting = True
                window.shutdown()
                window.close()
                window.deleteLater()
                self.app.processEvents()
                store.close()


if __name__ == "__main__":
    unittest.main()

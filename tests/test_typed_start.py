from __future__ import annotations

import io
import json
import tempfile
import unittest
from pathlib import Path

from PySide6.QtWidgets import QApplication

from pomodorough import tui
from pomodorough.cli import main as cli_main
from pomodorough.core import task_from_title
from pomodorough.storage import Store
from pomodorough.terminal import LocalTimer
from test_real_breaks import _window


def _app() -> QApplication:
    return QApplication.instance() or QApplication([])


def _add_task(store: Store, title: str) -> dict[str, str]:
    task = task_from_title(title)
    store.queue_task_operation("upsert", task)
    return task


class TypedStartWindowTests(unittest.TestCase):
    def test_preview_and_execute_focus_new_and_existing_tasks(self) -> None:
        _app()
        with tempfile.TemporaryDirectory() as tmp:
            with _window(Path(tmp)) as window:
                _add_task(window.store, "Taxes")
                window._load_state()
                window._render()

                window.typed_start_field.set_text("50 taxes")
                self.assertEqual(window.typed_start_field.preview.text(), "Focus 50 min, Taxes")
                window.typed_start_field.submitted.emit("50 taxes")

                timer = window._current_timer()
                self.assertEqual(timer["status"], "running")
                self.assertEqual(timer["phase"], "focus")
                self.assertEqual(timer["plannedDurationMs"], 3_000_000)
                self.assertEqual(window.typed_start_field.text(), "")
                plan = window.store.day_plan(window.tasks, window.completions.done)
                today_ids = [entry["taskId"] for entry in plan.today]
                later_ids = [entry["taskId"] for entry in plan.later]
                self.assertIn(timer["taskId"], today_ids)
                self.assertNotIn(timer["taskId"], later_ids)

    def test_running_timer_queues_focus_as_plan_first_without_interrupting(self) -> None:
        _app()
        with tempfile.TemporaryDirectory() as tmp:
            with _window(Path(tmp)) as window:
                _add_task(window.store, "Taxes")
                landlord = _add_task(window.store, "Reply to landlord")
                window._load_state()
                window._render()
                window._execute_typed_start("25 taxes")
                running_id = window._current_timer()["id"]

                window.typed_start_field.set_text("50 landlord")
                self.assertIn(landlord["id"], window.typed_start_field.last_result.matches)

                window.typed_start_field.set_text("50 reply")
                self.assertIn("Next:", window.typed_start_field.preview.text())
                self.assertIn("Reply to landlord", window.typed_start_field.preview.text())
                planned: list[tuple[str, str]] = []
                window._plan_typed_task = lambda tid, pos: planned.append((tid, pos))
                self.assertTrue(window._execute_typed_start("50 reply"))
                self.assertEqual(planned, [(landlord["id"], "first")])
                # Running timer is untouched.
                self.assertEqual(window._current_timer()["id"], running_id)
                self.assertEqual(window._current_timer()["status"], "running")

    def test_done_task_is_reopened_before_starting(self) -> None:
        _app()
        with tempfile.TemporaryDirectory() as tmp:
            with _window(Path(tmp)) as window:
                garden = _add_task(window.store, "Garden")
                window.completions.toggle(garden["id"])
                window._load_state()
                window._render()
                self.assertIn(garden["id"].lower(), window.completions.done)

                self.assertTrue(window._execute_typed_start("flow garden"))
                self.assertNotIn(garden["id"].lower(), window.completions.done)
                timer = window._current_timer()
                self.assertEqual(timer["status"], "running")
                self.assertTrue(timer.get("openEnded"))
                self.assertEqual(timer.get("taskId"), garden["id"])

    def test_invisible_characters_use_core_cleaned_title_and_ctrl_k_dialog_works(self) -> None:
        _app()
        with tempfile.TemporaryDirectory() as tmp:
            with _window(Path(tmp)) as window:
                window.typed_start_dialog.open_prompt()
                window.typed_start_dialog.field.set_text("25 \u200bPaint door\u200b")
                self.assertIn("Paint door", window.typed_start_dialog.field.preview.text())
                window.typed_start_dialog.field.submitted.emit("25 \u200bPaint door\u200b")
                titles = [task["title"] for task in window.tasks]
                self.assertIn("Paint door", titles)
                self.assertEqual(window._current_timer()["status"], "running")

    def test_control_words_and_break_forms_work(self) -> None:
        _app()
        with tempfile.TemporaryDirectory() as tmp:
            with _window(Path(tmp)) as window:
                self.assertTrue(window._execute_typed_start("break 10"))
                timer = window._current_timer()
                self.assertEqual(timer["phase"], "short_break")
                self.assertEqual(timer["plannedDurationMs"], 600_000)
                self.assertNotIn("openEnded", timer)

                self.assertTrue(window._execute_typed_start("pause"))
                self.assertEqual(window._current_timer()["status"], "paused")
                self.assertTrue(window._execute_typed_start("resume"))
                self.assertEqual(window._current_timer()["status"], "running")
                self.assertTrue(window._execute_typed_start("cancel"))
                self.assertEqual(window._current_timer()["status"], "idle")


class TypedStartCliAndTuiTests(unittest.TestCase):
    def test_cli_start_parses_typed_text_through_core(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "store.db")
            try:
                stdout = io.StringIO()
                stderr = io.StringIO()
                code = cli_main(
                    ("start", "50 taxes", "--json"),
                    store=store,
                    stdout=stdout,
                    stderr=stderr,
                )
                self.assertEqual((code, stderr.getvalue()), (0, ""))
                state = json.loads(stdout.getvalue())
                self.assertEqual(state["status"], "running")
                self.assertEqual(state["plannedDurationMs"], 3_000_000)
                self.assertEqual(state["taskTitle"], "taxes")
                tasks = LocalTimer(store).tasks
                plan = store.day_plan(tasks)
                today_ids = [entry["taskId"] for entry in plan.today]
                self.assertIn(state["taskId"], today_ids)
            finally:
                store.close()

    def test_tui_prompt_preview_and_enter_execution(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "store.db")
            try:
                timer = LocalTimer(store)
                preview = tui._prompt_preview(timer, "flow 40 writing")
                self.assertIn("Flow 40 min", preview)
                self.assertIn("writing", preview)
                prompt = ""
                for ch in "flow 40 writing":
                    prompt, _msg = tui._handle_prompt_key(timer, prompt, ord(ch))
                prompt, _msg = tui._handle_prompt_key(timer, prompt, 10)
                self.assertIsNone(prompt)
                state = timer.state()
                self.assertEqual(state["status"], "running")
                self.assertEqual(state["plannedDurationMs"], 2_400_000)
                self.assertTrue(state["display"]["openEnded"])
            finally:
                store.close()

    def test_cli_typed_plan_and_active_queue_persist_day_plans(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "store.db")
            try:
                stdout = io.StringIO()
                stderr = io.StringIO()
                code = cli_main(("start", "+ milk", "--json"), store=store, stdout=stdout, stderr=stderr)
                self.assertEqual((code, stderr.getvalue()), (0, ""))
                plans = {p["taskId"]: p for p in store.stored_task_plans()}
                self.assertEqual(len(plans), 1)
                milk_id = next(iter(plans))
                self.assertIsNotNone(plans[milk_id]["day"])
                self.assertIn(milk_id, store.pending_task_plan_edits())

                # Running timer queues typed focus first in Today without interrupting.
                cli_main(("start", "25 writing", "--json"), store=store, stdout=io.StringIO(), stderr=io.StringIO())
                cli_main(("start", "taxes", "--json"), store=store, stdout=io.StringIO(), stderr=io.StringIO())
                tasks = LocalTimer(store).tasks
                today_ids = [row["taskId"] for row in store.day_plan(tasks).today]
                tasks_by_title = {t["title"]: t["id"] for t in tasks}
                self.assertEqual(today_ids[0], tasks_by_title["taxes"])
                self.assertIn(milk_id, today_ids)
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()

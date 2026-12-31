"""Today screen task actions, completion journal, and undo delete mixin."""

from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path
from typing import Any

from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QInputDialog, QMenu

from .controller_outcomes import EmitFailure
from .core import task_from_title
from .day_plan import adopt_legacy_board_plan
from .sentry_monitoring import capture_exception
from .shared_core import DayPlanResult, SharedCoreError
from .task_completions import BoardCompletions


def _room_group(room_id: str) -> str:
    return f"rooms/{hashlib.sha256(room_id.encode()).hexdigest()}"


class TodayWindowMixin:
    """Owns Today task rows, BoardCompletions journal, and Core day-plan edits."""

    def _build_today_journal(self: Any) -> None:
        self._board_prefs_path: Path = self.store.path.parent / "task_board.ini"
        self._board_prefs = QSettings(
            str(self._board_prefs_path), QSettings.Format.IniFormat
        )
        self.completions = BoardCompletions(self._board_prefs)
        self._board_room: str | None = None
        self._pending_delete_id: str | None = None
        self._pending_delete_title: str = ""

    def _connect_today_signals(self: Any) -> None:
        today = self.today_screen
        today.primary_action_requested.connect(self._primary_action)
        today.command_requested.connect(self._issue)
        today.stop_sound_requested.connect(self._stop_sound)
        today.skip_requested.connect(self._skip_phase)
        today.task_start_requested.connect(self._today_start_task)
        today.task_plan_toggled.connect(self._today_toggle_plan)
        today.task_done_toggled.connect(self._today_toggle_done)
        today.task_move_requested.connect(self._today_move_task)
        today.task_rename_requested.connect(self._today_rename_task)
        today.task_estimate_requested.connect(self._today_estimate_task)
        today.task_delete_requested.connect(self._today_request_delete)
        today.task_dropped_on_today.connect(self._today_drop_on_today)
        today.task_dropped_on_later.connect(self._today_drop_on_later)
        today.task_dropped_on_row.connect(self._today_drop_on_row)
        today.undo_banner.undo_requested.connect(self._today_undo_delete)
        today.undo_banner.dismiss_requested.connect(self._flush_today_pending_delete)

    def _adopt_legacy_board_once(self: Any) -> None:
        if self.tasks:
            adopt_legacy_board_plan(
                self.store,
                self._board_prefs,
                self.tasks,
                self.completions.done,
            )

    def _pending_delete_task_id(self: Any) -> str | None:
        return self._pending_delete_id

    def _use_board_workspace(
        self: Any, room_id: str | None, account: str | None
    ) -> None:
        prefs = getattr(self, "_board_prefs", None)
        if not isinstance(prefs, QSettings):
            return
        if room_id != self._board_room:
            if self._board_room is not None:
                prefs.endGroup()
            if room_id is not None:
                prefs.beginGroup(_room_group(room_id))
            self._board_room = room_id
            self.completions = BoardCompletions(prefs)
        if room_id is None and account:
            owner = hashlib.sha256(account.encode()).hexdigest()
            previous = prefs.value("boardOwner")
            if previous and previous != owner:
                self._clear_board_completions()
            if previous != owner:
                prefs.setValue("boardOwner", owner)
                prefs.sync()

    def _room_completions(self: Any, room_id: str) -> list[dict[str, Any]]:
        """The room's saved board marks, whether or not the board shows the room."""
        prefs = getattr(self, "_board_prefs", None)
        if not isinstance(prefs, QSettings):
            return []
        shown = self._board_room
        if shown is not None:
            prefs.endGroup()
        prefs.beginGroup(_room_group(room_id))
        try:
            return list(BoardCompletions(prefs).records.values())
        finally:
            prefs.endGroup()
            if shown is not None:
                prefs.beginGroup(_room_group(shown))

    def _clear_board_completions(self: Any) -> None:
        for key in (
            "boardOwner",
            "order",
            "completed",
            "taskCompletions",
            "pins",
            "pinDate",
            "estimates",
        ):
            self._board_prefs.remove(key)
        self.completions = BoardCompletions(self._board_prefs)
        if isinstance(self._board_prefs, QSettings):
            self._board_prefs.sync()

    def _flush_today_pending_delete(self: Any) -> None:
        task_id = self._pending_delete_id
        self._pending_delete_id = None
        self._pending_delete_title = ""
        self.today_screen.undo_banner.hide()
        if task_id:
            self._delete_task(task_id)
            self._render()

    def _today_undo_delete(self: Any) -> None:
        self._pending_delete_id = None
        self._pending_delete_title = ""
        self.today_screen.undo_banner.hide()
        self._withdraw_pending_task_delete()
        self._render()

    def _today_request_delete(self: Any, task_id: str) -> None:
        if self._history_resolution_active:
            return
        self._flush_today_pending_delete()
        title = next(
            (str(t["title"]) for t in self.tasks if t.get("id") == task_id), ""
        )
        if not title:
            return
        self._pending_delete_id = task_id
        self._pending_delete_title = title
        self._record_pending_task_delete(task_id)
        if self._pending_delete_id == task_id:
            self.today_screen.undo_banner.present(title)
        self._render()

    def _visible_today_tasks(self: Any) -> list[dict[str, Any]]:
        hidden = self._pending_delete_id
        if not hidden:
            return self.tasks
        return [task for task in self.tasks if task.get("id") != hidden]

    def _current_day_plan(self: Any) -> DayPlanResult:
        visible = self._visible_today_tasks()
        try:
            return self.store.day_plan(visible, self.completions.done)
        except (OSError, sqlite3.Error, SharedCoreError, ValueError):
            return DayPlanResult(today=[], later=[], plans=[], edits=[])

    def _apply_plan_action(self: Any, action: dict[str, Any]) -> None:
        if self._history_resolution_active:
            return
        try:
            self.store.apply_day_plan_action(
                action,
                tasks=self._visible_today_tasks(),
                done_ids=self.completions.done,
            )
        except (OSError, sqlite3.Error, SharedCoreError) as error:
            capture_exception(error)
            self._show_failure(EmitFailure(error))
            return
        except ValueError as error:
            self._show_failure(EmitFailure(error))
            return
        self._render()
        self._sync()

    def _toggle_task_completion(self: Any, task_id: str) -> None:
        cutover_fn = getattr(self.store, "event_log_cutover", None)
        if callable(cutover_fn) and isinstance(cutover_fn(), dict):
            done = task_id.lower() not in self.completions.done
            self.store.record_event_log_actions(
                [{"type": "task.complete", "taskId": task_id, "done": done}]
            )
            self.completions.record_v2_toggle(task_id, done)
            return
        self.completions.toggle(task_id)

    def _today_start_task(self: Any, task_id: str) -> None:
        if self._history_resolution_active:
            return
        self._flush_today_pending_delete()
        if task_id.lower() in self.completions.done:
            self._toggle_task_completion(task_id)
        state = self._render_timer_state()
        if state.active:
            self._apply_plan_action(
                {"type": "plan", "taskId": task_id, "position": "first", "anchorTaskId": None}
            )
            return
        self._start_board_task(task_id)

    def _today_toggle_plan(self: Any, task_id: str, section: str) -> None:
        if section == "today":
            self._apply_plan_action({"type": "unplan", "taskId": task_id})
        else:
            self._apply_plan_action(
                {"type": "plan", "taskId": task_id, "position": "last", "anchorTaskId": None}
            )

    def _today_toggle_done(self: Any, task_id: str) -> None:
        if self._history_resolution_active:
            return
        try:
            self._toggle_task_completion(task_id)
        except (OSError, ValueError) as error:
            self._show_failure(EmitFailure(error))
            return
        self._render()
        self._sync()

    def _today_move_task(self: Any, task_id: str, delta: int) -> None:
        plan = self._current_day_plan()
        ids = [str(row["taskId"]) for row in plan.today]
        if task_id not in ids:
            return
        index = ids.index(task_id)
        target = index + delta
        if not 0 <= target < len(ids):
            return
        position = "before" if delta < 0 else "after"
        self._apply_plan_action(
            {
                "type": "plan",
                "taskId": task_id,
                "position": position,
                "anchorTaskId": ids[target],
            }
        )

    def _today_drop_on_today(self: Any, task_id: str) -> None:
        self._apply_plan_action(
            {"type": "plan", "taskId": task_id, "position": "last", "anchorTaskId": None}
        )

    def _today_drop_on_later(self: Any, task_id: str) -> None:
        self._apply_plan_action({"type": "unplan", "taskId": task_id})

    def _today_drop_on_row(
        self: Any, dragged_id: str, target_id: str, position: str
    ) -> None:
        if dragged_id == target_id:
            return
        self._apply_plan_action(
            {
                "type": "plan",
                "taskId": dragged_id,
                "position": position if position in {"before", "after"} else "after",
                "anchorTaskId": target_id,
            }
        )

    def _today_estimate_task(self: Any, task_id: str, estimate: int | None) -> None:
        self._apply_plan_action(
            {"type": "estimate", "taskId": task_id, "estimate": estimate}
        )

    def _today_rename_task(self: Any, task_id: str) -> None:
        if self._history_resolution_active:
            return
        current = next(
            (str(t["title"]) for t in self.tasks if t.get("id") == task_id), ""
        )
        new_title, accepted = QInputDialog.getText(
            self,
            self.strings.text("today.rename_title"),
            self.strings.text("today.rename_prompt"),
            text=current,
        )
        if not accepted or not new_title.strip():
            return
        try:
            task_from_title(new_title)
        except ValueError as error:
            self.notice.emit(str(error))
            return
        self._rename_task(task_id, new_title)

    def _open_switch_task_menu(self: Any) -> None:
        menu = QMenu(self)
        done = self.completions.done
        pending = self._pending_delete_id
        for task in self.tasks:
            tid = str(task.get("id") or "")
            if not tid or tid == pending or tid.lower() in done:
                continue
            menu.addAction(str(task["title"])).triggered.connect(
                lambda _checked=False, target=tid: self._start_board_task(target)
            )
        if menu.isEmpty():
            self._start_board_task(None)
            return
        anchor = self.today_screen.back_to_it
        menu.exec(anchor.mapToGlobal(anchor.rect().bottomLeft()))

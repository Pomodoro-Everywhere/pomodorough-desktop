"""Typed-start wiring for the desktop window and global Ctrl/Cmd+K dialog."""

from __future__ import annotations

import sqlite3
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtGui import QKeySequence, QShortcut

from .controller_outcomes import EmitFailure
from .core import ACTIVE_STATUSES, BREAK_PHASES, TERMINAL_STATUSES
from .day_plan import local_today_iso
from .device_role import DEFAULT_ROLE
from .sentry_monitoring import capture_exception
from .shared_core import SharedCoreError, StartParseResult
from .storage_model import _default_shared_core
from .typed_start import (
    next_break_phase_for,
    parse_start_text,
    preview_start_result,
)
from .typed_start_field import TypedStartDialog, TypedStartField


class TypedStartWindowMixin:
    """Adds Core-backed typed start to the Today/Timer screen and Ctrl/Cmd+K."""

    def _build_typed_start(self: Any) -> None:
        self.typed_start_field = TypedStartField(
            self.strings,
            self._parse_typed_start,
            self.today_screen,
            show_close_button=True,
        )
        self.typed_start_field.submitted.connect(self._submit_inline_typed_start)
        self.typed_start_field.cancelled.connect(self._close_inline_typed_start)
        self.typed_start_field.hide()
        self.today_screen.typed_start_slot.addWidget(self.typed_start_field)
        self.today_screen.typed_start_requested.connect(self._open_inline_typed_start)
        self.typed_start_dialog = TypedStartDialog(
            self.strings, self._parse_typed_start, self._execute_typed_start, self
        )
        self._quick_start_shortcut = QShortcut(QKeySequence("Ctrl+K"), self)
        self._quick_start_shortcut.activated.connect(self._open_typed_start_dialog)

    def _open_typed_start_dialog(self: Any) -> None:
        if (
            self.page_stack.currentIndex() == 0
            and getattr(self, "_device_role", DEFAULT_ROLE) == DEFAULT_ROLE
        ):
            self._open_inline_typed_start()
            return
        self.typed_start_dialog.open_prompt()

    def _open_inline_typed_start(self: Any) -> None:
        if self._mutation_blocked():
            return
        self.typed_start_field.show()
        self.typed_start_field.input.setFocus(Qt.FocusReason.ShortcutFocusReason)
        self.typed_start_field.input.selectAll()

    def _close_inline_typed_start(self: Any) -> None:
        self.typed_start_field.clear_input()
        self.typed_start_field.hide()
        if self.page_stack.currentIndex() == 0:
            self.today_screen.type_to_start_button.setFocus(
                Qt.FocusReason.OtherFocusReason
            )

    def _submit_inline_typed_start(self: Any, text: str) -> None:
        if self._execute_typed_start(text):
            self.typed_start_field.clear_input()
            self.typed_start_field.hide()

    def _typed_start_done_ids(self: Any) -> set[str]:
        completions = getattr(self, "completions", None)
        if completions is not None:
            return set(completions.done)
        return set()

    def _parse_typed_start(
        self: Any, text: str
    ) -> tuple[StartParseResult | None, str, dict[str, str]]:
        core = getattr(self.store, "_shared_core", None) or _default_shared_core()
        timer = self._current_timer()
        next_break = next_break_phase_for(self._selected_phase(), self.history)
        done_ids = self._typed_start_done_ids()
        try:
            result = parse_start_text(
                core,
                text=text,
                tasks=self.tasks,
                done_ids=done_ids,
                selected_task_id=self.settings.get("selectedTaskId"),
                next_break_phase=next_break,
                timer_status=str(timer.get("status", "idle")),
            )
        except (SharedCoreError, ValueError):
            return None, "", {}
        break_ms = self._preview_break_duration_ms("idle", result.phase or next_break)
        flow_pref = bool(
            getattr(getattr(self, "desktop_settings", None), "keep_counting_after_zero", False)
        )
        preview = preview_start_result(
            self.strings,
            result,
            flow_preference=flow_pref,
            durations_ms=self.settings.get("durationsMs", {}),
            break_duration_ms=break_ms,
        )
        titles = {str(task["id"]): str(task["title"]) for task in self.tasks if task.get("id")}
        return result, preview, titles

    def _execute_typed_start(self: Any, text: str) -> bool:
        if self._mutation_blocked():
            return False
        result, _preview, _titles = self._parse_typed_start(text)
        if result is None or result.action == "none":
            return False
        try:
            return self._apply_typed_start_result(result)
        except (OSError, sqlite3.Error, SharedCoreError) as error:
            capture_exception(error)
            self._show_failure(EmitFailure(error))
            return False
        except ValueError as error:
            self._show_failure(EmitFailure(error))
            return False

    def _apply_typed_start_result(self: Any, result: StartParseResult) -> bool:
        action = result.action
        if action in {"pause", "resume", "finish", "cancel"}:
            self._issue(action)
            return True
        if action == "skip":
            self._skip_phase()
            return True
        task_id = self._prepare_typed_task(result.task)
        if action == "plan":
            if task_id is None:
                return False
            self._plan_typed_task(task_id, result.position or "last")
            self._load_state()
            self._render()
            self._sync()
            return True
        if action == "startFocus":
            return self._start_typed_focus(result, task_id)
        if action == "startBreak":
            return self._start_typed_break(result)
        return False

    def _prepare_typed_task(self: Any, task: dict[str, Any] | None) -> str | None:
        if task is None:
            return None
        task_id = str(task["taskId"])
        if task.get("isNew"):
            self.store.queue_task_operation(
                "upsert", {"id": task_id, "title": str(task["title"])}
            )
        if task_id.lower() in self._typed_start_done_ids():
            if hasattr(self, "_toggle_task_completion"):
                self._toggle_task_completion(task_id)
            else:
                self.completions.toggle(task_id)
        return task_id

    def _plan_typed_task(self: Any, task_id: str, position: str) -> None:
        """Plan the task for today via Core's task.planDay.v1."""
        self.store.set_selected_task_id(task_id, next_only=True)
        self.store.apply_day_plan_action(
            {
                "type": "plan",
                "taskId": task_id,
                "position": position if position in {"first", "last"} else "last",
                "anchorTaskId": None,
            },
            done_ids=self._typed_start_done_ids(),
        )

    def _ensure_task_planned_today(self: Any, task_id: str) -> None:
        today = local_today_iso()
        if any(
            isinstance(plan, dict)
            and plan.get("taskId") == task_id
            and plan.get("day") == today
            for plan in self.store.stored_task_plans()
        ):
            return
        self.store.apply_day_plan_action(
            {
                "type": "plan",
                "taskId": task_id,
                "position": "last",
                "anchorTaskId": None,
            },
            done_ids=self._typed_start_done_ids(),
        )

    def _start_typed_focus(
        self: Any, result: StartParseResult, task_id: str | None
    ) -> bool:
        if task_id is not None:
            self.store.set_selected_task_id(task_id)
            self._ensure_task_planned_today(task_id)
        flow_pref = bool(
            getattr(getattr(self, "desktop_settings", None), "keep_counting_after_zero", False)
        )
        open_ended = bool(result.open_ended or flow_pref)
        self._start_or_restart_typed(
            "focus",
            task_id=task_id,
            open_ended=open_ended,
            planned_duration_ms=result.planned_duration_ms,
        )
        return True

    def _start_typed_break(self: Any, result: StartParseResult) -> bool:
        phase = result.phase if result.phase in BREAK_PHASES else "short_break"
        self._start_or_restart_typed(
            phase,
            task_id=None,
            open_ended=False,
            planned_duration_ms=result.planned_duration_ms,
        )
        return True

    def _start_or_restart_typed(
        self: Any,
        phase: str,
        *,
        task_id: str | None,
        open_ended: bool,
        planned_duration_ms: int | None,
    ) -> None:
        self.store.set_selected_phase(phase)
        self._load_state()
        timer = self._current_timer()
        status = timer.get("status", "idle")
        if status in ACTIVE_STATUSES:
            return
        durations = self.settings["durationsMs"]
        if status in TERMINAL_STATUSES:
            self._owned_controller("timer")._claim_unfinished_completion(
                self._timer_context()
            )
            self._load_state()
            self.store.queue_restart(
                self.timer,
                phase,
                durations,
                task_id,
                open_ended=open_ended,
                planned_duration_ms=planned_duration_ms,
            )
        else:
            self.store.queue_command(
                "start",
                self.timer,
                phase,
                durations,
                task_id,
                open_ended=open_ended,
                planned_duration_ms=planned_duration_ms,
            )
        self._load_state()
        self._render()
        self._sync()

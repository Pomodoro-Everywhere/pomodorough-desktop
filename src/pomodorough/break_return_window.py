"""Window side of a break: the suggestion while it runs, "Back to it?" after."""

from __future__ import annotations

from typing import Any

from .break_moment import asks_back_to_it, break_suggestion, in_break
from .core import parse_timestamp_ms
from .timer_state import TimerRenderState


class BreakReturnWindowMixin:
    """DESIGN §5: a break asks for nothing, and its end asks before focus."""

    def _build_break_return(self: Any) -> None:
        prompt = self.today_screen.back_to_it
        prompt.continue_requested.connect(self._continue_after_break)
        prompt.switch_requested.connect(self._switch_after_break)
        prompt.stop_requested.connect(self._stop_after_break)

    def _render_break_moment(self: Any, state: TimerRenderState) -> None:
        source = state.source_timer
        breaking = in_break(source)
        asking = asks_back_to_it(source)
        screen = self.today_screen
        timer_id = source.get("id")
        screen.break_suggestion.show_suggestion(
            break_suggestion(timer_id) if breaking and timer_id else None
        )
        screen.primary_button.setVisible(not asking)
        if asking:
            task = self._break_return_task()
            screen.back_to_it.ask(
                task[1] if task else None, not self._history_resolution_active
            )
        else:
            screen.back_to_it.hide()

    def _break_return_task(self: Any) -> tuple[str, str] | None:
        """The focus task before the break, or the selected one, if still open."""
        done = self.completions.done
        pending = self._pending_delete_task_id()
        open_tasks = {
            task["id"]: task["title"]
            for task in self.tasks
            if task["id"].lower() not in done and task["id"] != pending
        }
        last_focus = max(
            (row for row in self.history if row.get("phase") == "focus"),
            key=lambda row: parse_timestamp_ms(
                row.get("completedAt") or row.get("endedAt")
            )
            or 0,
            default=None,
        )
        for task_id in (
            (last_focus or {}).get("taskId"),
            self.settings.get("selectedTaskId"),
        ):
            if task_id in open_tasks:
                return task_id, open_tasks[task_id]
        return None

    def _continue_after_break(self: Any) -> None:
        task = self._break_return_task()
        self._start_board_task(task[0] if task else None)

    def _switch_after_break(self: Any) -> None:
        self._open_switch_task_menu()

    def _stop_after_break(self: Any) -> None:
        self._issue("clear")

"""Render a credit receipt only for a focus session in retained history."""

from datetime import date
from typing import Any

from .core import BREAK_PHASES, counted_run_ms, parse_timestamp_ms, shown_run_minutes, task_summaries_today
from .history_timetable import midnight
from .localization import Strings


def credited_focus(
    timer: dict[str, Any], history: list[dict[str, Any]]
) -> dict[str, Any] | None:
    if timer.get("status") == "completed" and timer.get("phase") == "focus" and timer.get("id"):
        return next((
            row for row in history if row.get("timerId") == timer["id"]
            and row.get("status") == "completed" and row.get("phase") == "focus"
        ), None)
    if timer.get("phase") not in BREAK_PHASES or timer.get("status") not in {"running", "paused"}:
        return None
    # An automatic break may replace the focus timer in the same render.
    # Identify this as the last focus today even on a manually started break.
    latest = None
    since = midnight(date.today())
    for row in history:
        if row.get("phase") != "focus" or row.get("status") != "completed":
            continue
        stamp = parse_timestamp_ms(row.get("completedAt") or row.get("endedAt"))
        if stamp is not None and stamp >= since:
            since, latest = stamp, row
    return latest


def credit_text(
    strings: Strings, focus: dict[str, Any], title: str, goal: int,
    history: list[dict[str, Any]], next_action: str | None,
) -> str:
    task_id = focus.get("taskId")
    if not title:
        title = strings.text("task.deleted" if task_id else "task.unassigned")
    minutes = shown_run_minutes(counted_run_ms(focus))
    key = "timer.credit" if next_action else "timer.last_credit"
    parts = [strings.text(key, task=title, minutes=minutes)]
    if task_id:
        summary = task_summaries_today([{"id": task_id}], history)[str(task_id)]
        count = summary["finished"]
        parts.append(
            strings.text("timer.task_goal", count=count, goal=goal)
            if goal else strings.plural("timer.task_progress", count)
        )
    if next_action:
        parts.append(strings.text("timer.next_action", action=next_action))
    return " · ".join(parts)

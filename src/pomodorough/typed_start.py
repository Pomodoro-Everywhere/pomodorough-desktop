"""Typed start backed solely by Core's ``start.parse.v1`` (DESIGN §8)."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from .core import BREAK_PHASES, completed_focus_count_for_day
from .localization import Strings
from .shared_core import (
    SharedCoreDispatcher,
    StartParseResult,
    start_parse_v1,
)

_REASON_KEYS = {
    "timerActive": "typed_start.reason_timer_active",
    "noActiveTimer": "typed_start.reason_no_active_timer",
    "missingTitle": "typed_start.reason_missing_title",
    "invalidTitle": "typed_start.reason_invalid_title",
}

_CONTROL_KEYS = {
    "pause": "status.primary.pause",
    "resume": "status.primary.resume",
    "finish": "status.finish",
    "cancel": "status.cancel",
    "skip": "status.skip_unknown",
}


def next_break_phase_for(
    selected_phase: str, history: list[dict[str, Any]]
) -> str:
    if selected_phase in BREAK_PHASES:
        return selected_phase
    completed = completed_focus_count_for_day(history)
    if completed > 0 and completed % 4 == 0:
        return "long_break"
    return "short_break"


def parse_start_text(
    core: SharedCoreDispatcher,
    *,
    text: str,
    tasks: Iterable[Mapping[str, Any]],
    done_ids: set[str] | frozenset[str],
    selected_task_id: str | None,
    next_break_phase: str,
    timer_status: str,
) -> StartParseResult:
    done_lower = {task_id.lower() for task_id in done_ids}
    seen: set[str] = set()
    payload_tasks: list[dict[str, Any]] = []
    for task in tasks:
        task_id = task.get("id")
        title = task.get("title")
        if not isinstance(task_id, str) or not task_id or task_id in seen:
            continue
        if not isinstance(title, str) or not title:
            continue
        seen.add(task_id)
        payload_tasks.append(
            {
                "id": task_id,
                "title": title,
                "done": task_id.lower() in done_lower,
            }
        )
    status = timer_status if timer_status in {
        "idle", "running", "paused", "completed", "cancelled", "superseded",
    } else "idle"
    break_phase = next_break_phase if next_break_phase in BREAK_PHASES else "short_break"
    return start_parse_v1(
        core,
        text=text,
        tasks=payload_tasks,
        selected_task_id=selected_task_id if selected_task_id in seen else None,
        next_break_phase=break_phase,
        timer_status=status,
    )


def _whole_minutes(duration_ms: int) -> int:
    return max(1, round(duration_ms / 60_000))


def preview_start_result(
    strings: Strings,
    result: StartParseResult,
    *,
    flow_preference: bool,
    durations_ms: Mapping[str, int],
    break_duration_ms: int | None = None,
) -> str:
    action = result.action
    if action == "none":
        key = _REASON_KEYS.get(result.reason or "")
        return strings.text(key) if key else ""
    if action == "startFocus":
        return _preview_focus(strings, result, flow_preference, durations_ms)
    if action == "startBreak":
        phase = result.phase if result.phase in BREAK_PHASES else "short_break"
        ms = result.planned_duration_ms or break_duration_ms or int(durations_ms.get(phase, 300_000))
        return strings.text(
            "typed_start.preview_break",
            phase=strings.text(f"phase.{phase}"),
            minutes=_whole_minutes(ms),
        )
    if action == "plan":
        return _preview_plan(strings, result)
    key = _CONTROL_KEYS.get(action)
    return strings.text(key) if key else ""


def _preview_focus(
    strings: Strings,
    result: StartParseResult,
    flow_preference: bool,
    durations_ms: Mapping[str, int],
) -> str:
    open_ended = result.open_ended or flow_preference
    ms = result.planned_duration_ms or int(durations_ms.get("focus", 1_500_000))
    minutes = _whole_minutes(ms)
    title = result.task["title"] if result.task else ""
    if open_ended:
        if title:
            return strings.text("typed_start.preview_flow", minutes=minutes, task=title)
        return strings.text("typed_start.preview_flow_untitled", minutes=minutes)
    if title:
        return strings.text("typed_start.preview_focus", minutes=minutes, task=title)
    return strings.text("typed_start.preview_focus_untitled", minutes=minutes)


def _preview_plan(strings: Strings, result: StartParseResult) -> str:
    title = result.task["title"] if result.task else ""
    if not title:
        return ""
    if result.position == "first":
        if result.planned_duration_ms:
            return strings.text(
                "typed_start.preview_next_minutes",
                task=title,
                minutes=_whole_minutes(result.planned_duration_ms),
            )
        return strings.text("typed_start.preview_next", task=title)
    return strings.text("typed_start.preview_plan", task=title)

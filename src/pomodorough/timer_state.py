"""Presentation state for the timer dial and controls."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .core import (
    ACTIVE_STATUSES,
    BREAK_PHASES,
    PHASES,
    elapsed_ms,
    flow_lap_progress,
    format_flow_overtime,
    format_remaining,
    in_flow_overtime,
    timer_for_display,
)
from .localization import Strings


def default_durations_ms() -> dict[str, int]:
    return {
        phase: int(definition["default_minutes"]) * 60_000
        for phase, definition in PHASES.items()
    }


def coerced_durations_ms(settings: dict[str, Any]) -> dict[str, int]:
    raw = settings.get("durationsMs") if isinstance(settings, dict) else {}
    raw = raw if isinstance(raw, dict) else {}
    resolved = default_durations_ms()
    for phase in PHASES:
        try:
            value = int(raw[phase]) if not isinstance(raw.get(phase), bool) else 0
        except (KeyError, TypeError, ValueError):
            continue
        if 60_000 <= value <= 10_800_000 and value % 60_000 == 0:
            resolved[phase] = value
    return resolved


def coerced_planned_ms(timer: dict[str, Any], fallback_ms: int) -> int:
    try:
        planned = int(timer.get("plannedDurationMs"))
    except (TypeError, ValueError):
        return max(1, fallback_ms)
    if isinstance(timer.get("plannedDurationMs"), bool) or planned <= 0:
        return max(1, fallback_ms)
    return planned


def status_labels_for(strings: Strings) -> dict[str, str]:
    return {
        status: strings.text(f"status.rail.{status}")
        for status in ("idle", "running", "paused", "completed", "cancelled", "superseded")
    }


@dataclass(frozen=True)
class TimerRenderState:
    source_timer: dict[str, Any]
    display_timer: dict[str, Any]
    status: str
    elapsed: int
    planned: int
    remaining: int
    now_ms: int | None = None

    @property
    def active(self) -> bool:
        return self.status in ACTIVE_STATUSES

    @property
    def is_open_ended(self) -> bool:
        return self.active and self.display_timer.get("openEnded") is True

    @property
    def in_flow(self) -> bool:
        return in_flow_overtime(self.display_timer, self.elapsed)

    @property
    def display_time_text(self) -> str:
        if self.in_flow:
            return format_flow_overtime(self.elapsed - self.planned)
        return format_remaining(self.remaining)

    @property
    def display_progress(self) -> float:
        if self.in_flow:
            return flow_lap_progress(self.elapsed, self.planned)
        return self.elapsed / self.planned

    @property
    def display_phase_id(self) -> str:
        if self.in_flow:
            return "dusk"
        return str(self.display_timer["phase"])


def build_timer_render_state(
    source_timer: dict[str, Any],
    *,
    selected_phase: str,
    settings: dict[str, Any],
    now_ms: int,
    preview_phase: str | None = None,
    break_duration_ms: int | None = None,
) -> TimerRenderState:
    status = source_timer.get("status", "idle")
    display_phase = preview_phase if preview_phase in PHASES else selected_phase
    if display_phase not in PHASES:
        display_phase = "focus"
    durations_ms = coerced_durations_ms(settings)
    if (
        break_duration_ms is not None
        and display_phase in BREAK_PHASES
        and status in {"idle", "completed"}
    ):
        durations_ms = {**durations_ms, display_phase: break_duration_ms}
    timer = timer_for_display(source_timer, display_phase, durations_ms)
    if status == "idle" and display_phase in BREAK_PHASES and break_duration_ms is not None:
        timer = {**timer, "plannedDurationMs": break_duration_ms}
    try:
        elapsed = elapsed_ms(timer, now_ms)
    except (TypeError, ValueError):
        elapsed = 0
    if status == "cancelled":
        elapsed = 0
    planned = coerced_planned_ms(timer, durations_ms[display_phase])
    return TimerRenderState(
        source_timer,
        timer,
        status,
        elapsed,
        planned,
        max(0, planned - elapsed),
        now_ms,
    )

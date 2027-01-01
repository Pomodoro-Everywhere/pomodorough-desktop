from __future__ import annotations

import hashlib
import os
import re
import time
import unicodedata
import uuid
from collections.abc import Mapping
from copy import deepcopy
from datetime import date, datetime
from functools import lru_cache
from math import ceil
from typing import Any

PHASES = {
    "focus": {"label": "Focus", "default_minutes": 25},
    "short_break": {"label": "Short break", "default_minutes": 5},
    "long_break": {"label": "Long break", "default_minutes": 15},
}
ACTIVE_STATUSES = {"running", "paused"}
TERMINAL_STATUSES = {"completed", "cancelled", "superseded"}
BREAK_PHASES = frozenset({"short_break", "long_break"})
CANONICAL_DURATION_MAX_MS = 14_400_000
TASK_NAMESPACE = b"pomodorough.task.v1\x00"
_RFC3339_OFFSET = re.compile(
    r"^(?P<date>\d{4}-\d{2}-\d{2})T(?P<time>\d{2}:\d{2}:\d{2})"
    r"(?P<fraction>\.\d{1,9})?(?P<zone>Z|[+-]\d{2}:\d{2})$"
)


def empty_timer(phase: str, duration_ms: int) -> dict[str, Any]:
    return {
        "id": "",
        "phase": phase,
        "status": "idle",
        "plannedDurationMs": duration_ms,
        "elapsedAtAnchorMs": 0,
        "anchorAt": None,
        "lastIntent": None,
        "taskId": None,
    }


def normalize_task_title(value: str) -> str:
    normalized = unicodedata.normalize("NFC", value)
    start = 0
    end = len(normalized)
    while start < end and not normalized[start].isprintable():
        start += 1
    while end > start and not normalized[end - 1].isprintable():
        end -= 1
    return normalized[start:end]


def task_id_for_title(value: str) -> str:
    title = normalize_task_title(value)
    digest = bytearray(hashlib.sha256(TASK_NAMESPACE + title.encode("utf-8")).digest()[:16])
    digest[6] = (digest[6] & 0x0F) | 0x80
    digest[8] = (digest[8] & 0x3F) | 0x80
    return str(uuid.UUID(bytes=bytes(digest)))


class TaskTitleError(ValueError):
    """A task title that the shared title rules reject."""


class BlankTaskTitleError(TaskTitleError):
    pass


class TaskTitleTooLongError(TaskTitleError):
    pass


def task_from_title(value: str) -> dict[str, str]:
    title = normalize_task_title(value)
    if not title:
        raise BlankTaskTitleError(
            "Enter a task name with at least one printable character."
        )
    if len(title.encode("utf-8")) > 512:
        raise TaskTitleTooLongError("Task names must be 512 bytes or fewer.")
    return {"id": task_id_for_title(title), "title": title}


TASK_OPERATION_TYPES = frozenset({"upsert", "delete", "rename"})


def titled_task(operation: dict[str, Any]) -> dict[str, str] | None:
    """The task a task operation's ``title`` names, or None when it names none."""
    title = operation.get("title")
    if not isinstance(title, str):
        return None
    try:
        return task_from_title(title)
    except ValueError:
        return None


def rebuild_tasks(
    base_tasks: list[dict[str, Any]], pending: list[dict[str, Any]]
) -> list[dict[str, str]]:
    tasks = {
        str(task["id"]): {"id": str(task["id"]), "title": str(task["title"])}
        for task in base_tasks
        if task.get("id") and task.get("title")
    }
    ordered = sorted(
        pending,
        key=lambda item: (
            int(item.get("hlcWallMs", 0)),
            int(item.get("hlcCounter", 0)),
            str(item.get("id", "")),
        ),
    )
    for operation in ordered:
        task_id = operation.get("taskId")
        if not isinstance(task_id, str) or not task_id:
            continue
        if operation.get("type") in {"delete", "rename"}:
            # A rename removes its old identity like a delete; the plan
            # upserts the new identity separately (Core 0.56.0).
            tasks.pop(task_id, None)
        elif operation.get("type") == "upsert":
            title = operation.get("title")
            if not isinstance(title, str):
                continue
            try:
                task = task_from_title(title)
            except ValueError:
                continue
            if task_id == task["id"]:
                tasks[task_id] = task
    return sorted(
        tasks.values(),
        key=lambda task: (task["title"].encode("utf-8"), task["id"].encode("utf-8")),
    )


def project_auto_start_breaks(
    canonical: bool, pending: list[dict[str, Any]]
) -> bool:
    enabled = canonical
    for operation in sorted(
        pending,
        key=lambda item: (
            int(item.get("hlcWallMs", 0)),
            int(item.get("hlcCounter", 0)),
            str(item.get("deviceId", "")),
            str(item.get("id", "")),
        ),
    ):
        if isinstance(operation.get("enabled"), bool):
            enabled = operation["enabled"]
    return enabled


def project_durations(
    canonical: dict[str, int], pending: list[dict[str, Any]]
) -> dict[str, int]:
    durations = {
        phase: int(canonical.get(phase, definition["default_minutes"] * 60_000))
        for phase, definition in PHASES.items()
    }
    for operation in sorted(
        pending,
        key=lambda item: (
            int(item.get("hlcWallMs", 0)),
            int(item.get("hlcCounter", 0)),
            str(item.get("id", "")),
        ),
    ):
        phase = operation.get("phase")
        duration_ms = operation.get("durationMs")
        if (
            phase in PHASES
            and isinstance(duration_ms, int)
            and not isinstance(duration_ms, bool)
            and 60_000 <= duration_ms <= 10_800_000
            and duration_ms % 60_000 == 0
        ):
            durations[phase] = duration_ms
    return durations


def _local_tz_signature() -> tuple[str | None, tuple[str, str], int, int, int]:
    return (os.environ.get("TZ"), time.tzname, time.timezone, time.altzone, time.daylight)


@lru_cache(maxsize=4096)
def _local_day_for_timestamp(
    timestamp: str, tz_signature: tuple[str | None, tuple[str, str], int, int, int]
) -> date | None:
    del tz_signature
    try:
        return datetime.fromisoformat(timestamp).astimezone().date()
    except (TypeError, ValueError):
        return None


def task_summaries_today(
    tasks: list[dict[str, Any]], history: list[dict[str, Any]], now: datetime | None = None
) -> dict[str, dict[str, int]]:
    local_day = (now or datetime.now().astimezone()).astimezone().date()
    tz_signature = _local_tz_signature()
    summaries = {
        str(task["id"]): {"finished": 0, "timeMs": 0}
        for task in tasks
        if task.get("id")
    }
    for item in history:
        task_id = str(item.get("taskId") or "")
        if (
            task_id not in summaries
            or item.get("phase") != "focus"
            or item.get("status") != "completed"
        ):
            continue
        completed_at = item.get("completedAt") or item.get("endedAt")
        if completed_at is None:
            continue
        raw = completed_at if type(completed_at) is str else str(completed_at)
        if _local_day_for_timestamp(raw, tz_signature) == local_day:
            summaries[task_id]["finished"] += 1
            summaries[task_id]["timeMs"] += counted_run_ms(item)
    return summaries


def recorded_elapsed_ms(item: Mapping[str, Any]) -> int | None:
    """Return the run time Core recorded, or None for a row stored before it."""
    elapsed = item.get("elapsedMs")
    return elapsed if type(elapsed) is int and elapsed >= 0 else None


def shown_run_minutes(milliseconds: int) -> int:
    """Whole minutes for a run time, as every client shows it.

    Half a minute rounds up, and any run above 0 shows at least 1 minute,
    so a 29 s run never reads as 0 min. Arrival rows and task totals use
    this one rule.
    """
    if milliseconds <= 0:
        return 0
    return max(1, (milliseconds + 30_000) // 60_000)


def counted_run_ms(item: Mapping[str, Any]) -> int:
    elapsed = recorded_elapsed_ms(item)
    if elapsed is not None:
        return elapsed
    # Core counts the plan for a completed row stored before elapsedMs existed.
    return max(0, int(item.get("plannedDurationMs") or 0))


def completed_focus_count_for_day(
    history: list[dict[str, Any]], now: datetime | str | None = None
) -> int:
    if isinstance(now, str):
        try:
            reference = datetime.fromisoformat(now)
        except ValueError:
            return 0
    else:
        reference = now or datetime.now().astimezone()
    local_day = reference.astimezone().date()
    tz_signature = _local_tz_signature()
    count = 0
    for item in history:
        if item.get("phase") != "focus" or item.get("status") != "completed":
            continue
        completed_at = item.get("completedAt") or item.get("endedAt")
        if completed_at is None:
            continue
        raw = completed_at if type(completed_at) is str else str(completed_at)
        if _local_day_for_timestamp(raw, tz_signature) == local_day:
            count += 1
    return count


def long_break_progress(completed_focus_count: int) -> int:
    return ((completed_focus_count - 1) % 4) + 1 if completed_focus_count > 0 else 0


@lru_cache(maxsize=2048)
def parse_timestamp_ms(value: str | None) -> int | None:
    if not value or _RFC3339_OFFSET.fullmatch(value) is None:
        return None
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.utcoffset() is None:
            return None
        return int(parsed.timestamp() * 1000)
    except (OverflowError, TypeError, ValueError):
        return None


def is_open_ended(timer: Mapping[str, Any] | None) -> bool:
    return (
        bool(timer)
        and timer.get("openEnded") is True
        and timer.get("phase") == "focus"
    )


def elapsed_limit_ms(timer: Mapping[str, Any] | None) -> int:
    if not timer:
        return 0
    if is_open_ended(timer):
        return CANONICAL_DURATION_MAX_MS
    return max(0, int(timer.get("plannedDurationMs") or 0))


def elapsed_ms(timer: dict[str, Any] | None, now_ms: int) -> int:
    if not timer:
        return 0
    limit = elapsed_limit_ms(timer)
    elapsed = min(limit, max(0, int(timer.get("elapsedAtAnchorMs") or 0)))
    if timer.get("status") == "running":
        anchor_ms = parse_timestamp_ms(timer.get("anchorAt"))
        if anchor_ms is not None:
            elapsed += max(0, now_ms - anchor_ms)
    return min(limit, max(0, elapsed))


def in_flow_overtime(timer: Mapping[str, Any] | None, elapsed: int) -> bool:
    if not is_open_ended(timer):
        return False
    assert timer is not None
    if timer.get("status") not in ACTIVE_STATUSES:
        return False
    planned = max(0, int(timer.get("plannedDurationMs") or 0))
    return planned > 0 and elapsed >= planned


def format_flow_overtime(overtime_ms: int) -> str:
    total_seconds = max(0, overtime_ms // 1000)
    minutes, seconds = divmod(total_seconds, 60)
    return f"+{minutes:02d}:{seconds:02d}"


def flow_lap_progress(elapsed: int, planned: int) -> float:
    if planned <= 0 or elapsed <= planned:
        return 0.0
    return ((elapsed - planned) % planned) / planned


@lru_cache(maxsize=1)
def _compatibility_shared_core() -> Any:
    from .shared_core import SharedCore

    return SharedCore()


def _shared_core_projection(
    base_timer: dict[str, Any] | None,
    base_history: list[dict[str, Any]],
    pending: list[dict[str, Any]],
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """Compatibility reader backed by production SharedCore projection."""
    commands = _compatibility_commands(pending)
    base = _compatibility_projection_base(base_timer, base_history)
    now = _compatibility_projection_now(commands, base["canonicalTimer"])
    projection = _compatibility_shared_core().apply_projection_v2(
        _compatibility_projection_input(base, commands, now)
    )
    return projection.canonical_timer, projection.history


def _compatibility_commands(
    pending: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    commands: list[dict[str, Any]] = []
    for index, raw_command in enumerate(pending, start=1):
        command = {key: value for key, value in raw_command.items() if value is not None}
        command.setdefault("deviceId", "desktop-compat")
        command.setdefault("deviceSequence", index)
        commands.append(command)
    return commands


def _compatibility_projection_base(
    base_timer: dict[str, Any] | None,
    base_history: list[dict[str, Any]],
) -> dict[str, Any]:
    timer = deepcopy(base_timer)
    if timer is not None:
        timer.pop("_historyId", None)
        timer = {key: value for key, value in timer.items() if value is not None}
    history = [
        {key: value for key, value in item.items() if value is not None and key != "pending"}
        for item in deepcopy(base_history)
    ]
    if timer is not None and any(
        item.get("timerId") == timer.get("id") for item in history
    ):
        timer = None
    return {
        "canonicalTimer": timer,
        "history": history,
        "tasks": [],
        "durationsMs": {
            phase: definition["default_minutes"] * 60_000
            for phase, definition in PHASES.items()
        },
        "autoStartBreaks": False,
        "selectedTaskId": None,
    }


def _compatibility_projection_now(
    commands: list[dict[str, Any]], timer: dict[str, Any] | None
) -> str:
    timestamps = [
        str(command["occurredAt"])
        for command in commands
        if isinstance(command.get("occurredAt"), str)
    ]
    if timestamps:
        now = max(timestamps)
    elif timer is not None and isinstance(timer.get("anchorAt"), str):
        now = str(timer["anchorAt"])
    else:
        now = "1970-01-01T00:00:00.000Z"
    return now


def _compatibility_projection_input(
    base: dict[str, Any], commands: list[dict[str, Any]], now: str
) -> dict[str, Any]:
    return {
        "base": base,
        "pending": {
            "commands": commands,
            "taskOperations": [],
            "durationOperations": [],
            "autoStartOperations": [],
            "selectedTaskOperations": [],
        },
        "now": now,
    }


def reduce_command(
    timer: dict[str, Any] | None,
    history: list[dict[str, Any]],
    command: dict[str, Any],
    sessions: dict[str, dict[str, Any]] | None = None,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    del sessions
    return _shared_core_projection(timer, history, [command])


def rebuild_optimistic(
    base_timer: dict[str, Any] | None,
    base_history: list[dict[str, Any]],
    pending: list[dict[str, Any]],
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    return _shared_core_projection(base_timer, base_history, pending)


def format_remaining(duration_ms: int) -> str:
    total_seconds = max(0, ceil(duration_ms / 1000))
    minutes, seconds = divmod(total_seconds, 60)
    return f"{minutes:02d}:{seconds:02d}"


def timer_for_display(
    timer: dict[str, Any],
    selected_phase: str,
    durations_ms: dict[str, int],
) -> dict[str, Any]:
    """Show the next interval after completion while retaining terminal state elsewhere."""
    if timer.get("status") == "completed":
        return empty_timer(selected_phase, int(durations_ms[selected_phase]))
    return timer

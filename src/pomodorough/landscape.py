"""Local-calendar span builders and peak summaries for history.landscape.v1."""

from __future__ import annotations

import calendar
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone, tzinfo
from typing import Any

from .core import parse_timestamp_ms, shown_run_minutes
from .localization import Strings
from .shared_core import LandscapeResult

RANGE_MODES: tuple[str, ...] = ("day", "week", "month", "quarter", "year")


@dataclass(frozen=True)
class LandscapeSpan:
    """One local-calendar span passed to ``history.landscape.v1``."""

    start: str
    end: str
    start_date: date
    end_date: date
    label: str
    drill_mode: str | None
    drill_anchor: date | None

    def to_core(self) -> dict[str, str]:
        return {"start": self.start, "end": self.end}


def local_tz() -> tzinfo:
    return datetime.now().astimezone().tzinfo or timezone.utc


def _midnight_utc(day: date, tz: tzinfo | None) -> str:
    local_dt = (
        datetime(day.year, day.month, day.day, 0, 0, 0)
        if tz is None
        else datetime(day.year, day.month, day.day, 0, 0, 0, tzinfo=tz)
    )
    try:
        utc_dt = local_dt.astimezone(timezone.utc)
    except (OSError, OverflowError, ValueError):
        utc_dt = datetime(day.year, day.month, day.day, 0, 0, 0, tzinfo=timezone.utc)
    return utc_dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _week_start(day: date) -> date:
    return day - timedelta(days=day.weekday())


def _add_months(year: int, month: int, delta: int) -> tuple[int, int]:
    total = year * 12 + (month - 1) + delta
    return divmod(total, 12)[0], divmod(total, 12)[1] + 1


def _day_span(day: date, tz: tzinfo | None, *, drill: bool) -> LandscapeSpan:
    next_day = day + timedelta(days=1)
    return LandscapeSpan(
        start=_midnight_utc(day, tz),
        end=_midnight_utc(next_day, tz),
        start_date=day,
        end_date=day,
        label=day.strftime("%a %b %d").replace(" 0", " "),
        drill_mode="day" if drill else None,
        drill_anchor=day if drill else None,
    )


def _quarter_spans(anchor: date, tz: tzinfo | None) -> list[LandscapeSpan]:
    end_monday = _week_start(anchor)
    first_monday = end_monday - timedelta(weeks=12)
    spans: list[LandscapeSpan] = []
    for index in range(13):
        monday = first_monday + timedelta(weeks=index)
        next_monday = monday + timedelta(days=7)
        sunday = monday + timedelta(days=6)
        label = (
            f"{monday.strftime('%b %d').replace(' 0', ' ')}"
            f" – {sunday.strftime('%b %d').replace(' 0', ' ')}"
        )
        spans.append(
            LandscapeSpan(
                start=_midnight_utc(monday, tz),
                end=_midnight_utc(next_monday, tz),
                start_date=monday,
                end_date=sunday,
                label=label,
                drill_mode="week",
                drill_anchor=monday,
            )
        )
    return spans


def _year_spans(anchor: date, tz: tzinfo | None) -> list[LandscapeSpan]:
    spans: list[LandscapeSpan] = []
    for month in range(1, 13):
        first = date(anchor.year, month, 1)
        ny, nm = _add_months(anchor.year, month, 1)
        next_first = date(ny, nm, 1)
        last_day = date(anchor.year, month, calendar.monthrange(anchor.year, month)[1])
        spans.append(
            LandscapeSpan(
                start=_midnight_utc(first, tz),
                end=_midnight_utc(next_first, tz),
                start_date=first,
                end_date=last_day,
                label=first.strftime("%B %Y"),
                drill_mode="month",
                drill_anchor=first,
            )
        )
    return spans


def build_spans(
    mode: str, anchor: date, tz: tzinfo | None = None
) -> list[LandscapeSpan]:
    if mode == "day":
        return [_day_span(anchor, tz, drill=False)]
    if mode == "week":
        monday = _week_start(anchor)
        return [_day_span(monday + timedelta(days=i), tz, drill=True) for i in range(7)]
    if mode == "month":
        days = calendar.monthrange(anchor.year, anchor.month)[1]
        first = date(anchor.year, anchor.month, 1)
        return [_day_span(first + timedelta(days=i), tz, drill=True) for i in range(days)]
    if mode == "quarter":
        return _quarter_spans(anchor, tz)
    if mode == "year":
        return _year_spans(anchor, tz)
    raise ValueError(f"Unsupported landscape mode: {mode}")


def step_anchor(mode: str, anchor: date, delta: int) -> date:
    if mode == "day":
        return anchor + timedelta(days=delta)
    if mode == "week":
        return anchor + timedelta(weeks=delta)
    if mode == "month":
        year, month = _add_months(anchor.year, anchor.month, delta)
        return date(year, month, 1)
    if mode == "quarter":
        return anchor + timedelta(weeks=13 * delta)
    if mode == "year":
        return date(max(1970, anchor.year + delta), 1, 1)
    raise ValueError(f"Unsupported landscape mode: {mode}")


def range_heading(mode: str, spans: list[LandscapeSpan]) -> str:
    if not spans:
        return ""
    first, last = spans[0].start_date, spans[-1].end_date
    if mode == "day":
        return first.strftime("%A, %b %d, %Y").replace(" 0", " ")
    if mode == "month":
        return first.strftime("%B %Y")
    if mode == "year":
        return str(first.year)
    left = first.strftime("%b %d").replace(" 0", " ")
    right = last.strftime("%b %d, %Y").replace(" 0", " ")
    return f"{left} – {right}"


def empty_landscape(spans: list[LandscapeSpan]) -> LandscapeResult:
    start = spans[0].start if spans else _midnight_utc(date.today(), None)
    end = spans[-1].end if spans else _midnight_utc(date.today() + timedelta(days=1), None)
    return LandscapeResult(
        window_start=start,
        window_end=end,
        near=((0, 500), (10_000, 500)),
        far=((0, 1_100), (10_000, 1_100)),
        peaks=(),
    )


def format_focus_duration(elapsed_ms: int, strings: Strings) -> str:
    minutes = shown_run_minutes(max(0, elapsed_ms))
    if minutes >= 60:
        hours, rem = divmod(minutes, 60)
        return strings.text("mountains.hours_minutes", hours=hours, minutes=rem)
    return strings.text("duration.minutes", minutes=minutes)


def _format_local_clock(timestamp: str, tz: tzinfo | None = None) -> str:
    ms = parse_timestamp_ms(timestamp)
    if ms is None:
        return ""
    utc = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(milliseconds=ms)
    try:
        dt = utc.astimezone(tz)
    except (OSError, OverflowError, ValueError):
        dt = utc
    return dt.strftime("%H:%M")


def _task_title(
    item: dict[str, Any] | None,
    known_tasks: dict[str, dict[str, Any]],
    strings: Strings,
) -> str:
    if not isinstance(item, dict):
        return strings.text("phase.focus")
    task_id = item.get("taskId")
    if not task_id:
        return strings.text("phase.focus")
    known = known_tasks.get(str(task_id))
    if isinstance(known, dict) and known.get("title"):
        return str(known["title"])
    return strings.text("task.deleted")


def day_peak_summary(
    peak: dict[str, Any],
    history_by_id: dict[str, dict[str, Any]],
    known_tasks: dict[str, dict[str, Any]],
    strings: Strings,
    *,
    tz: tzinfo | None = None,
) -> tuple[str, str]:
    history_id = str(peak.get("historyId") or "")
    item = history_by_id.get(history_id)
    title = _task_title(item, known_tasks, strings)
    elapsed_ms = int(peak.get("elapsedMs") or 0)
    duration = format_focus_duration(elapsed_ms, strings)
    started = peak.get("startedAt")
    estimated = bool(item.get("startEstimated")) if isinstance(item, dict) else False
    ended_clock = _format_local_clock(str(peak.get("endedAt") or ""), tz)
    if not started or estimated:
        when = strings.text("mountains.ended_at", time=ended_clock)
    else:
        started_clock = _format_local_clock(str(started), tz)
        when = strings.text(
            "mountains.time_range", start=started_clock, end=ended_clock
        )
    return title, f"{when} · {duration}"


def span_peak_summary(
    peak: dict[str, Any],
    spans: list[LandscapeSpan],
    history_by_id: dict[str, dict[str, Any]],
    known_tasks: dict[str, dict[str, Any]],
    strings: Strings,
) -> tuple[str, str]:
    index = int(peak.get("span", 0))
    span_label = spans[index].label if 0 <= index < len(spans) else ""
    sessions = int(peak.get("sessions", 0))
    elapsed_ms = int(peak.get("elapsedMs", 0))
    duration = format_focus_duration(elapsed_ms, strings)
    count_text = strings.plural("mountains.sessions", sessions)
    parts = [duration, count_text]
    longest_id = str(peak.get("longestHistoryId") or "")
    longest = history_by_id.get(longest_id)
    if isinstance(longest, dict):
        longest_title = _task_title(longest, known_tasks, strings)
        parts.append(strings.text("mountains.longest", task=longest_title))
    return span_label, " · ".join(parts)


def window_fraction(
    window_start: str, window_end: str, now_ms: int | None
) -> float | None:
    if now_ms is None:
        return None
    start_ms = parse_timestamp_ms(window_start)
    end_ms = parse_timestamp_ms(window_end)
    if start_ms is None or end_ms is None or end_ms <= start_ms:
        return None
    if not start_ms <= now_ms <= end_ms:
        return None
    return (now_ms - start_ms) / (end_ms - start_ms)


__all__ = [
    "RANGE_MODES",
    "LandscapeSpan",
    "build_spans",
    "day_peak_summary",
    "empty_landscape",
    "format_focus_duration",
    "local_tz",
    "range_heading",
    "span_peak_summary",
    "step_anchor",
    "window_fraction",
]

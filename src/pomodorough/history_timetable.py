"""Local day strips and summaries for the retained history."""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any

from PySide6.QtCore import QDate, QDateTime, QLocale, QRectF, Qt, QTime, Signal
from PySide6.QtGui import QBrush, QColor, QMouseEvent, QPainter, QPen
from PySide6.QtWidgets import (
    QDateEdit,
    QDialog,
    QLabel,
    QListWidget,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from .ui_motion import reveal
from .arrival_minutes_wording import arrival_minutes
from .core import counted_run_ms, parse_timestamp_ms, shown_run_minutes
from .localization import Strings
from .railway_palette import HISTORY_BREAK_COLORS, MUTED, signal_accent
from .wrapping_check_box import WrappingCheckBox


@dataclass(frozen=True)
class Session:
    row: dict[str, Any]
    start: int
    end: int

    @classmethod
    def retained(cls, rows: list[dict[str, Any]]) -> list[Session]:
        sessions = []
        for row in rows:
            end = parse_timestamp_ms(row.get("completedAt") or row.get("endedAt"))
            if end is None:
                continue
            start = parse_timestamp_ms(row.get("startedAt"))
            if start is None or start > end:
                # Legacy interrupted sessions have only a plan. Draw a
                # marker at their end, never a full block of invented time.
                start = end if arrival_minutes(row).reads_as_planned else end - counted_run_ms(row)
            sessions.append(cls(row, start, end))
        return sorted(sessions, key=lambda session: session.start)

    def intersects(self, start: int, end: int) -> bool:
        return self.start < end and (self.end > start or self.start == start)

    def description(self, strings: Strings, tasks: dict[str, Any]) -> str:
        task_id = self.row.get("taskId")
        fallback = strings.text("task.deleted" if task_id else "task.unassigned")
        title = tasks.get(task_id, {}).get("title", fallback)
        phase = self.row.get("phase")
        phase_key = f"phase.{phase}"
        phase_text = strings.text(phase_key if phase_key in strings.messages else "phase.timer")
        status_text = strings.text(arrival_minutes(self.row).status_key)
        observed = (
            self.row.get("startEstimated") is not True
            and parse_timestamp_ms(self.row.get("startedAt")) == self.start
        )
        if not observed:
            return strings.text(
                "history.block_ended",
                task=title,
                end=_local_time(self.end),
                phase=phase_text,
                status=status_text,
            )
        return strings.text(
            "history.block",
            task=title,
            start=_local_time(self.start),
            end=_local_time(self.end),
            phase=phase_text,
            status=status_text,
        )


def _local_time(stamp: int) -> str:
    return QLocale().toString(QDateTime.fromMSecsSinceEpoch(stamp), QLocale.FormatType.ShortFormat)


def midnight(day: date) -> int:
    # Convert each midnight separately. A local day can be 23 or 25 hours,
    # and QDateTime handles 1970-01-01 on Windows where mktime() raises EINVAL.
    return QDateTime(QDate(day.year, day.month, day.day), QTime(0, 0)).toMSecsSinceEpoch()


def focus_totals(sessions: list[Session], day: date) -> tuple[int, int]:
    start, end = midnight(day), midnight(day + timedelta(days=1))
    credited = [
        counted_run_ms(session.row)
        for session in sessions
        if start <= session.end < end and session.row.get("phase") == "focus"
        and session.row.get("status") == "completed"
    ]
    return len(credited), shown_run_minutes(sum(credited))


def seven_day_trend(strings: Strings, sessions: list[Session], day: date) -> str:
    labels = []
    locale = QLocale()
    for offset in reversed(range(7)):
        target = day - timedelta(days=offset)
        _, minutes = focus_totals(sessions, target)
        weekday = locale.dayName(target.isoweekday(), QLocale.FormatType.ShortFormat)
        labels.append(strings.text("history.day_value", day=weekday, minutes=minutes))
    return strings.text("history.seven", days=" · ".join(labels))


def weekly_summary(
    strings: Strings, sessions: list[Session], tasks: dict[str, Any], day: date
) -> str:
    offset = (day.isoweekday() - QLocale().firstDayOfWeek().value) % 7
    first = day - timedelta(days=offset)
    start, end = midnight(first), midnight(first + timedelta(days=7))
    totals: Counter[str] = Counter()
    count = 0
    milliseconds = 0
    for session in sessions:
        row = session.row
        if not start <= session.end < end or row.get("phase") != "focus" or row.get("status") != "completed":
            continue
        count += 1
        elapsed = counted_run_ms(row)
        milliseconds += elapsed
        task_id = row.get("taskId")
        if task_id:
            totals[task_id] += elapsed
    hours, minutes = divmod(shown_run_minutes(milliseconds), 60)
    summary = strings.plural(
        "history.week", count, first=QLocale().toString(QDate(first.year, first.month, first.day), QLocale.FormatType.ShortFormat),
        duration=strings.text("duration.hours_minutes", hours=hours, minutes=minutes),
    )
    top = [
        strings.text("history.worked", task=tasks.get(key, {}).get("title", strings.text("task.deleted")),
                     minutes=shown_run_minutes(amount))
        for key, amount in totals.most_common(3)
    ]
    if top:
        summary += "\n" + strings.text("history.top", tasks=" · ".join(top))
    return summary


class DayStrip(QWidget):
    selected = Signal(int)

    def __init__(self, strings: Strings) -> None:
        super().__init__()
        self.blocks: list[tuple[float, float, str, bool]] = []
        self.edges = ("00:00", "24:00")
        self.current = -1
        self.setAccessibleName(strings.text("history.timetable"))
        self.setMinimumHeight(self.fontMetrics().lineSpacing() * 3)

    def show_day(self, start: int, end: int, sessions: list[Session]) -> None:
        left = QDateTime.fromMSecsSinceEpoch(start).time().toString("HH:mm")
        right = QDateTime.fromMSecsSinceEpoch(end).time().toString("HH:mm")
        self.edges = (left, "24:00" if right == "00:00" and end % 60_000 == 0 else right)
        self.setAccessibleDescription(" – ".join(self.edges))
        self.blocks = [
            ((max(start, item.start) - start) / (end - start),
             (min(end, item.end) - start) / (end - start),
             item.row.get("phase", ""), item.row.get("status") != "completed")
            for item in sessions
        ]
        self.update()

    def highlight(self, index: int) -> None:
        if self.current != index:
            self.current = index
            reveal(self)
            self.update()

    def _bounds(self, index: int) -> QRectF:
        first, last, _, _ = self.blocks[index]
        width = max(self.fontMetrics().averageCharWidth() / 2, (last - first) * self.width())
        return QRectF(min(first * self.width(), self.width() - width), 0, width, self.height() / 2)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        for index in reversed(range(len(self.blocks))):
            if self._bounds(index).contains(event.position()):
                self.selected.emit(index)
                return
        super().mousePressEvent(event)

    def paintEvent(self, event: Any) -> None:
        painter = QPainter(self)
        painter.fillRect(self.rect(), self.palette().base())
        colors = {**HISTORY_BREAK_COLORS, "focus": signal_accent(self.palette())}
        for index, (_, _, phase, interrupted) in enumerate(self.blocks):
            color = QColor(colors.get(phase, MUTED))
            brush = QBrush(color, Qt.BrushStyle.BDiagPattern if interrupted else Qt.BrushStyle.SolidPattern)
            painter.fillRect(self._bounds(index), brush)
        if 0 <= self.current < len(self.blocks):
            painter.setPen(QPen(self.palette().text(), 2))
            painter.drawRect(self._bounds(self.current))
        painter.setPen(self.palette().text().color())
        for label, alignment in zip(self.edges, (Qt.AlignmentFlag.AlignLeft, Qt.AlignmentFlag.AlignRight)):
            painter.drawText(self.rect(), alignment | Qt.AlignmentFlag.AlignBottom, label)
        painter.end()


class HistoryTimetable(QDialog):
    repeat = Signal(object)

    def __init__(self, strings: Strings, parent: QWidget) -> None:
        super().__init__(parent)
        self.strings = strings
        self.sessions: list[Session] = []
        self.visible_sessions: list[Session] = []
        self.tasks: dict[str, Any] = {}
        self.setWindowTitle(strings.text("history.timetable"))
        layout = QVBoxLayout(self)
        self.day = QDateEdit(QDate.currentDate())
        self.day.setMaximumDate(QDate(9999, 12, 23))
        self.day.setCalendarPopup(True)
        self.day.setAccessibleName(strings.text("history.day"))
        self.day.dateChanged.connect(self.refresh)
        self.summary = QLabel()
        self.summary.setTextFormat(Qt.TextFormat.PlainText)
        self.summary.setWordWrap(True)
        self.full_day = WrappingCheckBox(strings.text("history.full_day"))
        self.full_day.toggled.connect(self._show_range)
        self.strip = DayStrip(strings)
        self.legend = QLabel(strings.text("history.legend"))
        self.legend.setWordWrap(True)
        self.rows = QListWidget()
        self.rows.setWordWrap(True)
        self.rows.setStyleSheet(
            "QListWidget::item:selected { background: palette(highlight); color: palette(highlighted-text); }"
        )
        self.rows.setAccessibleName(strings.text("history.sessions"))
        self.rows.currentRowChanged.connect(self.strip.highlight)
        self.strip.selected.connect(self.rows.setCurrentRow)
        self.again = QPushButton(strings.text("history.repeat"))
        self.again.setEnabled(False)
        self.again.clicked.connect(self._repeat)
        for widget in (self.day, self.summary, self.full_day, self.strip, self.legend, self.rows, self.again):
            layout.addWidget(widget)

    def show_history(self, history: list[dict[str, Any]], tasks: dict[str, Any]) -> None:
        self.sessions = Session.retained(history)
        self.tasks = tasks
        self.refresh()

    def refresh(self) -> None:
        day = self.day.date().toPython()
        first = midnight(day)
        last = midnight(day + timedelta(days=1))
        self.summary.setText("\n".join([
            weekly_summary(self.strings, self.sessions, self.tasks, day),
            seven_day_trend(self.strings, self.sessions, day),
        ]))
        self.visible_sessions = [s for s in self.sessions if s.intersects(first, last)]
        self._show_range()
        reveal(self.summary)
        reveal(self.rows)
        self.rows.clear()
        for session in self.visible_sessions:
            self.rows.addItem(session.description(self.strings, self.tasks))
        self.again.setEnabled(bool(self.visible_sessions))
        if self.visible_sessions:
            self.rows.setCurrentRow(0)
        else:
            self.rows.addItem(self.strings.text("history.empty_day"))

    def _show_range(self) -> None:
        day = self.day.date().toPython()
        first = midnight(day)
        last = midnight(day + timedelta(days=1))
        self.full_day.setEnabled(bool(self.visible_sessions))
        if self.visible_sessions and not self.full_day.isChecked():
            left = max(first, min(s.start for s in self.visible_sessions))
            right = min(last, max(s.end for s in self.visible_sessions))
            padding = max(60_000, (right - left) // 20)
            first = max(first, ((left - padding) // 60_000) * 60_000)
            last = min(last, ((right + padding + 59_999) // 60_000) * 60_000)
        self.strip.show_day(first, last, self.visible_sessions)
        reveal(self.strip)

    def _repeat(self) -> None:
        index = self.rows.currentRow()
        if 0 <= index < len(self.visible_sessions):
            self.hide()
            self.repeat.emit(self.visible_sessions[index].row)

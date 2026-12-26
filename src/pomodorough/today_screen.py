"""Today screen: mountains strip, dial + typed start, finished, now, today, later."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from PySide6.QtCore import QDateTime, QEvent, QLocale, QObject, Qt, Signal
from PySide6.QtWidgets import (
    QBoxLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpacerItem,
    QVBoxLayout,
    QWidget,
)

from .break_prompt import BackToItPrompt, BreakSuggestion
from .core import (
    ACTIVE_STATUSES,
    PHASES,
    TERMINAL_STATUSES,
    completed_focus_count_for_day,
    counted_run_ms,
    long_break_progress,
    parse_timestamp_ms,
    shown_run_minutes,
    task_summaries_today,
)
from .day_plan import local_today_iso
from .localization import Strings
from .shared_core import DayPlanResult
from .task_undo_banner import TaskUndoBanner
from .timer_action_labels import primary_label, skip_label
from .timer_state import TimerRenderState, status_labels_for
from .timer_view import ClockWidget, ceiling_minutes
from .today_rows import TASK_MIME_TYPE, ElidingLabel, TaskRowData, TodayTaskRow
from .wrapping_push_button import WrappingPushButton

_WIDE_BREAKPOINT_PX = 840
_DEFAULT_NARROW_FINISHED = 2


class _DropSection(QWidget):
    """Drop target wrapping Today or Later so dragging onto empty space works."""

    task_dropped = Signal(str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setAcceptDrops(True)

    def dragEnterEvent(self, event: Any) -> None:
        if event.mimeData().hasFormat(TASK_MIME_TYPE):
            event.acceptProposedAction()

    def dropEvent(self, event: Any) -> None:
        raw = bytes(event.mimeData().data(TASK_MIME_TYPE)).decode("utf-8", errors="ignore")
        if raw:
            self.task_dropped.emit(raw)
            event.acceptProposedAction()


class _NowDivider(QWidget):
    """Current local time with a coral hairline dividing finished from planned."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("nowDivider")
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 4, 0, 4)
        row.setSpacing(8)
        self.time_label = QLabel()
        self.time_label.setObjectName("nowTimeLabel")
        self.line = QFrame()
        self.line.setObjectName("nowRule")
        self.line.setFrameShape(QFrame.Shape.HLine)
        self.line.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        row.addWidget(self.time_label)
        row.addWidget(self.line, 1)

    def update_time(self, now_ms: int | None) -> None:
        stamp = now_ms if now_ms is not None else int(datetime.now().timestamp() * 1000)
        dt = QDateTime.fromMSecsSinceEpoch(stamp)
        self.time_label.setText(QLocale.system().toString(dt.time(), QLocale.FormatType.ShortFormat))


class TodayScreen(QWidget):
    """Unified Today view: wide two-column or narrow stacked above-the-fold layout."""

    primary_action_requested = Signal()
    command_requested = Signal(str)
    stop_sound_requested = Signal()
    skip_requested = Signal()
    mountains_requested = Signal()
    task_start_requested = Signal(str)
    task_plan_toggled = Signal(str, str)
    task_done_toggled = Signal(str)
    task_move_requested = Signal(str, int)
    task_rename_requested = Signal(str)
    task_estimate_requested = Signal(str, object)
    task_delete_requested = Signal(str)
    task_dropped_on_today = Signal(str)
    task_dropped_on_later = Signal(str)
    task_dropped_on_row = Signal(str, str, str)

    def __init__(self, strings: Strings, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.strings = strings
        self._wide: bool | None = None
        self._device_role = "full"
        self._show_earlier = False
        self._show_done = False
        self._selected_row_id: str | None = None
        self._last_finished_args: tuple[
            list[dict[str, Any]], dict[str, dict[str, Any]], int | None
        ] | None = None
        self._secondary_command = "finish"
        self._observed_focus: str | None = None
        self._clock_sync_key: tuple[Any, ...] | None = None
        self._clock_seen_widths: set[int] = set()
        self._status_labels = status_labels_for(strings)
        self._row_widgets: dict[str, TodayTaskRow] = {}
        self.setObjectName("todayScreen")
        self._build_layout()

    def _build_layout(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        self.scroll = QScrollArea(self)
        self.scroll.setObjectName("todayScroll")
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setWidgetResizable(True)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.scroll.installEventFilter(self)
        outer.addWidget(self.scroll, 1)

        self._body = QWidget()
        self._body_layout = QVBoxLayout(self._body)
        self._body_layout.setContentsMargins(14, 4, 14, 14)
        self._body_layout.setSpacing(6)
        self._build_strip_header(self._body_layout)
        self._build_split_columns(self._body_layout)
        self.scroll.setWidget(self._body)

    def _build_strip_header(self, layout: QVBoxLayout) -> None:
        self.strip_button = QPushButton()
        self.strip_button.setObjectName("mountainsStripButton")
        self.strip_button.setAccessibleName(self.strings.text("today.open_mountains"))
        self.strip_button.setFlat(True)
        self.strip_button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.strip_button.clicked.connect(self.mountains_requested.emit)
        self.strip_layout = QVBoxLayout(self.strip_button)
        self.strip_layout.setContentsMargins(0, 0, 0, 0)
        self.strip_layout.setSpacing(0)
        layout.addWidget(self.strip_button)

    def set_mountains_strip_widget(self, widget: QWidget) -> None:
        while self.strip_layout.count():
            item = self.strip_layout.takeAt(0)
            if item.widget() is not None:
                item.widget().setParent(None)
        self.strip_layout.addWidget(widget)

    def _build_split_columns(self, layout: QVBoxLayout) -> None:
        self._split = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        self._split.setContentsMargins(0, 0, 0, 0)
        self._split.setSpacing(16)
        self._build_clock_column()
        self._build_day_column()
        self._split.addWidget(self.clock_column, 1)
        self._split.addWidget(self.day_column, 1)
        layout.addLayout(self._split, 1)

    def _build_clock_column(self) -> None:
        self.clock_column = QWidget()
        col = QVBoxLayout(self.clock_column)
        self._clock_col_layout = col
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(6)
        self._clock_top_spacer = QSpacerItem(
            0, 0, QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Fixed
        )
        col.addItem(self._clock_top_spacer)
        self.clock = ClockWidget(self.strings)
        self.clock.setMinimumWidth(0)
        self.clock_column.installEventFilter(self)
        self.remote_summary = QLabel()
        self.remote_summary.setObjectName("clockTask")
        self.remote_summary.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.remote_summary.setTextFormat(Qt.TextFormat.PlainText)
        self.remote_summary.setWordWrap(True)
        self.remote_summary.hide()
        self.clock_task = QLabel()
        self.clock_task.setObjectName("activeTaskTitle")
        self.clock_task.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.clock_task.setTextFormat(Qt.TextFormat.PlainText)
        self.clock_task.setWordWrap(True)
        self.active_task_context = self.clock_task
        self.break_suggestion = BreakSuggestion(self.strings)
        self.break_suggestion.hide()
        self.back_to_it = BackToItPrompt(self.strings)
        self.back_to_it.hide()
        self.controls_panel = QWidget()
        self._controls_layout = QVBoxLayout(self.controls_panel)
        self._controls_layout.setContentsMargins(0, 0, 0, 0)
        self._controls_layout.setSpacing(6)
        self._build_controls(self._controls_layout)
        self.typed_start_slot = QVBoxLayout()
        self.typed_start_slot.setContentsMargins(0, 2, 0, 2)
        self.typed_start_slot.setSpacing(0)
        col.addWidget(self.clock, 1)
        col.addWidget(self.remote_summary)
        col.addWidget(self.clock_task)
        col.addWidget(self.break_suggestion)
        col.addWidget(self.back_to_it)
        col.addWidget(self.controls_panel)
        col.addLayout(self.typed_start_slot)
        col.addStretch(0)

    def set_device_role(self, role: str) -> None:
        self._device_role = role
        is_remote = role == "remote"
        is_dial = role == "dial"
        self._clock_top_spacer.changeSize(
            0,
            0,
            QSizePolicy.Policy.Minimum,
            QSizePolicy.Policy.Expanding if is_remote else QSizePolicy.Policy.Fixed,
        )
        self._clock_col_layout.setStretch(0, 1 if is_remote else 0)
        self._clock_col_layout.setStretch(
            self._clock_col_layout.count() - 1, 1 if is_remote else 0
        )
        self._clock_col_layout.invalidate()
        self.remote_summary.setVisible(is_remote)
        if is_dial or is_remote:
            self.finished_container.hide()
            self.now_divider.hide()

    def render_remote_summary(self, phase_label: str, time_text: str) -> None:
        text = f"{phase_label} · {time_text}"
        if self.remote_summary.text() != text:
            self.remote_summary.setText(text)

    def _build_controls(self, layout: QVBoxLayout) -> None:
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        row.addStretch(1)
        self.primary_button = WrappingPushButton(
            primary_label(self.strings, "idle", "focus")
        )
        self.primary_button.setObjectName("primaryButton")
        self.primary_button.clicked.connect(self.primary_action_requested.emit)
        self.finish_button = WrappingPushButton(self.strings.text("status.finish"))
        self.finish_button.clicked.connect(
            lambda: self.command_requested.emit(self._secondary_command)
        )
        self.cancel_button = WrappingPushButton(self.strings.text("status.cancel"))
        self.cancel_button.setObjectName("dangerButton")
        self.cancel_button.clicked.connect(lambda: self.command_requested.emit("cancel"))
        self.skip_button = WrappingPushButton(skip_label(self.strings, None))
        self.skip_button.setObjectName("skipButton")
        self.skip_button.clicked.connect(self.skip_requested.emit)
        self.stop_sound_button = WrappingPushButton(self.strings.text("status.stop_sound"))
        self.stop_sound_button.clicked.connect(self.stop_sound_requested.emit)
        self.stop_sound_button.hide()
        for btn in (
            self.primary_button,
            self.finish_button,
            self.cancel_button,
            self.skip_button,
            self.stop_sound_button,
        ):
            row.addWidget(btn)
        row.addStretch(1)
        layout.addLayout(row)

    def _build_day_column(self) -> None:
        self.day_column = QWidget()
        col = QVBoxLayout(self.day_column)
        col.setContentsMargins(0, 0, 0, 0)
        col.setSpacing(6)
        self._build_finished_section()
        self.now_divider = _NowDivider(self)
        self._build_today_section()
        self._build_later_section()
        self._build_done_section()
        self.undo_banner = TaskUndoBanner(self.strings)
        self.undo_banner.hide()
        col.addWidget(self.finished_container)
        col.addWidget(self.now_divider)
        col.addWidget(self.today_section)
        col.addWidget(self.later_section)
        col.addWidget(self.done_section)
        col.addWidget(self.undo_banner)
        col.addStretch(1)

    def _build_finished_section(self) -> None:
        self.finished_container = QWidget()
        layout = QVBoxLayout(self.finished_container)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(2)
        self.earlier_button = QPushButton()
        self.earlier_button.setObjectName("linkButton")
        self.earlier_button.setFlat(True)
        self.earlier_button.clicked.connect(self._toggle_earlier)
        self.earlier_button.hide()
        self.finished_rows_layout = QVBoxLayout()
        self.finished_rows_layout.setContentsMargins(0, 0, 0, 0)
        self.finished_rows_layout.setSpacing(2)
        layout.addWidget(self.earlier_button, 0, Qt.AlignmentFlag.AlignLeft)
        layout.addLayout(self.finished_rows_layout)

    def _build_today_section(self) -> None:
        self.today_section = _DropSection()
        self.today_section.task_dropped.connect(self.task_dropped_on_today.emit)
        layout = QVBoxLayout(self.today_section)
        layout.setContentsMargins(0, 2, 0, 2)
        layout.setSpacing(2)
        self.today_heading = QLabel(self.strings.text("today.section_today"))
        self.today_heading.setObjectName("sectionHeading")
        self.today_empty = QLabel(self.strings.text("today.empty_plan"))
        self.today_empty.setObjectName("mutedLabel")
        self.today_empty.setWordWrap(True)
        self.today_rows_layout = QVBoxLayout()
        self.today_rows_layout.setContentsMargins(0, 0, 0, 0)
        self.today_rows_layout.setSpacing(2)
        layout.addWidget(self.today_heading)
        layout.addWidget(self.today_empty)
        layout.addLayout(self.today_rows_layout)

    def _build_later_section(self) -> None:
        self.later_section = _DropSection()
        self.later_section.task_dropped.connect(self.task_dropped_on_later.emit)
        layout = QVBoxLayout(self.later_section)
        layout.setContentsMargins(0, 4, 0, 2)
        layout.setSpacing(2)
        self.later_heading = QLabel(self.strings.text("today.section_later"))
        self.later_heading.setObjectName("sectionHeading")
        self.later_rows_layout = QVBoxLayout()
        self.later_rows_layout.setContentsMargins(0, 0, 0, 0)
        self.later_rows_layout.setSpacing(2)
        layout.addWidget(self.later_heading)
        layout.addLayout(self.later_rows_layout)

    def _build_done_section(self) -> None:
        self.done_section = QWidget()
        layout = QVBoxLayout(self.done_section)
        layout.setContentsMargins(0, 4, 0, 2)
        layout.setSpacing(2)
        self.done_toggle = QPushButton()
        self.done_toggle.setObjectName("linkButton")
        self.done_toggle.setFlat(True)
        self.done_toggle.clicked.connect(self._toggle_done)
        self.done_rows_widget = QWidget()
        self.done_rows_layout = QVBoxLayout(self.done_rows_widget)
        self.done_rows_layout.setContentsMargins(0, 0, 0, 0)
        self.done_rows_layout.setSpacing(2)
        self.done_rows_widget.hide()
        layout.addWidget(self.done_toggle, 0, Qt.AlignmentFlag.AlignLeft)
        layout.addWidget(self.done_rows_widget)

    def status_labels(self) -> dict[str, str]:
        return self._status_labels

    def apply_responsive_layout(self, viewport_width: int, viewport_height: int) -> None:
        wide = viewport_width >= _WIDE_BREAKPOINT_PX or viewport_width > viewport_height
        self._size_strip(viewport_height, wide)
        if wide == self._wide:
            return
        self._wide = wide
        self._split.setStretch(0, 2 if wide else 1)
        self._split.setStretch(1, 3 if wide else 1)
        if wide:
            self._arrange_wide()
        else:
            self._arrange_narrow()
        if self._last_finished_args is not None:
            self._render_finished(*self._last_finished_args)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if (
            watched is self.clock_column
            and event.type() in (QEvent.Type.Resize, QEvent.Type.LayoutRequest)
        ) or (watched is self.scroll and event.type() == QEvent.Type.Resize):
            self._sync_clock_height()
        return super().eventFilter(watched, event)

    def _sync_clock_height(self) -> None:
        width = self.clock_column.contentsRect().width()
        if width <= 0:
            return
        if self.day_column.isHidden():
            self._clock_sync_key = None
            self._clock_seen_widths.clear()
            self._set_clock_vertical_policy(QSizePolicy.Policy.Ignored)
            if self.clock.minimumHeight() != 0:
                self.clock.setMinimumHeight(0)
            if self.clock.maximumHeight() != width:
                self.clock.setMaximumHeight(width)
            return
        self._set_clock_vertical_policy(QSizePolicy.Policy.Expanding)
        day_hint = self.day_column.sizeHint()
        key = (
            self.scroll.width(),
            self.scroll.height(),
            self._wide,
            day_hint.width(),
            day_hint.height(),
            self.finished_container.sizeHint().height(),
        )
        if key != self._clock_sync_key:
            self._clock_sync_key = key
            self._clock_seen_widths.clear()
        if width in self._clock_seen_widths and width > self.clock.minimumHeight():
            # Scrollbar hide/show oscillated between two widths; keep the shorter
            # height that fits without the scrollbar so layout converges.
            return
        self._clock_seen_widths.add(width)
        if self.clock.minimumHeight() != width or self.clock.maximumHeight() != width:
            self.clock.setFixedHeight(width)

    def _set_clock_vertical_policy(self, vertical: QSizePolicy.Policy) -> None:
        policy = self.clock.sizePolicy()
        if policy.verticalPolicy() != vertical:
            policy.setVerticalPolicy(vertical)
            self.clock.setSizePolicy(policy)

    def _size_strip(self, viewport_height: int, wide: bool) -> None:
        strip_ratio = 0.13 if wide else 0.064
        strip_h = max(44, min(120, round(viewport_height * strip_ratio)))
        self.strip_button.setMaximumHeight(strip_h)
        self.strip_button.setMinimumHeight(strip_h)

    def _arrange_wide(self) -> None:
        self._split.setDirection(QBoxLayout.Direction.LeftToRight)
        self._body_layout.removeWidget(self.finished_container)
        day_layout = self.day_column.layout()
        assert isinstance(day_layout, QVBoxLayout)
        day_layout.insertWidget(0, self.finished_container)
        self.now_divider.show()

    def _arrange_narrow(self) -> None:
        self._split.setDirection(QBoxLayout.Direction.TopToBottom)
        day_layout = self.day_column.layout()
        assert isinstance(day_layout, QVBoxLayout)
        day_layout.removeWidget(self.finished_container)
        # Narrow order: strip -> finished -> dial + controls -> typed start -> Today -> Later -> Done
        self._body_layout.insertWidget(1, self.finished_container)
        self.now_divider.hide()

    def render_clock(
        self,
        state: TimerRenderState,
        history: list[dict[str, Any]],
        *,
        focus_count: int | None = None,
    ) -> None:
        phase_label = (
            self.strings.text("phase.flow")
            if state.in_flow
            else self.strings.text(f"phase.{state.display_timer['phase']}")
        )
        completed = (
            completed_focus_count_for_day(history)
            if focus_count is None
            else focus_count
        )
        progress = long_break_progress(completed)
        changed = self.clock.dots != progress
        self.clock.set_state(
            state.display_time_text,
            phase_label,
            self._status_labels.get(state.status, state.status),
            state.display_progress,
            ceiling_minutes(state.display_timer.get("plannedDurationMs", state.planned)),
            dots=progress,
            phase_id=state.display_phase_id,
            ended=state.status in TERMINAL_STATUSES,
            open_ended=state.is_open_ended,
        )
        if changed and self._observed_focus and any(
            item.get("timerId") == self._observed_focus
            and item.get("phase") == "focus"
            and item.get("status") == "completed"
            for item in history
        ):
            self._observed_focus = None
            self.clock.celebrate_focus()
        if state.active and state.source_timer.get("phase") == "focus":
            self._observed_focus = state.source_timer.get("id")
        elif state.status in {"cancelled", "superseded"}:
            self._observed_focus = None

    def render_controls(
        self,
        state: TimerRenderState,
        *,
        selected_phase: str,
        mutations_enabled: bool,
        sound_active: bool,
        skip_destination: str | None = None,
    ) -> None:
        self.primary_button.setText(
            primary_label(self.strings, state.status, selected_phase, in_flow=state.in_flow)
        )
        self.primary_button.setEnabled(
            mutations_enabled and state.status in {"idle"} | ACTIVE_STATUSES | TERMINAL_STATUSES
        )
        if state.in_flow and state.active:
            self._secondary_command = "pause" if state.status == "running" else "resume"
            self.finish_button.setText(
                self.strings.text(
                    "status.primary.pause"
                    if state.status == "running"
                    else "status.primary.resume"
                )
            )
        else:
            self._secondary_command = "finish"
            self.finish_button.setText(self.strings.text("status.finish"))
        self.finish_button.setVisible(state.active)
        self.cancel_button.setVisible(state.active)
        self.finish_button.setEnabled(mutations_enabled and state.active)
        self.cancel_button.setEnabled(mutations_enabled and state.active)
        self.skip_button.setVisible(not state.active)
        self.skip_button.setText(skip_label(self.strings, skip_destination))
        self.skip_button.setEnabled(mutations_enabled and skip_destination in PHASES)
        self.stop_sound_button.setVisible(sound_active)

    def render_day(
        self,
        *,
        plan: DayPlanResult,
        tasks: list[dict[str, Any]],
        done_ids: set[str] | frozenset[str],
        history: list[dict[str, Any]],
        known_tasks: dict[str, dict[str, Any]],
        now_ms: int | None,
        dimmed: bool,
    ) -> None:
        self.now_divider.update_time(now_ms)
        self._render_finished(history, known_tasks, now_ms)
        summaries = task_summaries_today(tasks, history)
        by_id = {str(t["id"]): str(t["title"]) for t in tasks if t.get("id")}
        done_lower = {item.lower() for item in done_ids}
        today_rows = self._build_today_rows(plan.today, by_id, summaries)
        later_rows = self._build_later_rows(plan.later, by_id, summaries)
        done_rows = self._build_done_rows(tasks, done_lower, summaries)
        self._row_widgets.clear()
        self._rebuild_row_group(self.today_rows_layout, today_rows)
        self.today_empty.setVisible(not today_rows)
        self._rebuild_row_group(self.later_rows_layout, later_rows)
        self.later_section.setVisible(bool(later_rows))
        self._render_done_group(done_rows)
        self.day_column.setProperty("dimmed", dimmed)

    def _render_finished(
        self,
        history: list[dict[str, Any]],
        known_tasks: dict[str, dict[str, Any]],
        now_ms: int | None,
    ) -> None:
        self._last_finished_args = (history, known_tasks, now_ms)
        today_sessions = self._finished_today(history, now_ms)
        self._clear_layout(self.finished_rows_layout)
        self.finished_container.setVisible(
            self._device_role == "full" and bool(today_sessions)
        )
        if self._device_role != "full" or not today_sessions:
            return
        limit = len(today_sessions) if (self._wide or self._show_earlier) else _DEFAULT_NARROW_FINISHED
        hidden = max(0, len(today_sessions) - limit)
        if hidden > 0 and not self._show_earlier:
            self.earlier_button.setText(self.strings.text("today.show_earlier", count=hidden))
            self.earlier_button.show()
        elif self._show_earlier and len(today_sessions) > _DEFAULT_NARROW_FINISHED and not self._wide:
            self.earlier_button.setText(self.strings.text("today.hide_earlier"))
            self.earlier_button.show()
        else:
            self.earlier_button.hide()
        for item in today_sessions[-limit:]:
            self.finished_rows_layout.addWidget(self._finished_row(item, known_tasks))

    @staticmethod
    def _finished_today(
        history: list[dict[str, Any]], now_ms: int | None
    ) -> list[dict[str, Any]]:
        reference = local_today_iso(now_ms)
        rows: list[tuple[int, dict[str, Any]]] = []
        for item in history:
            if item.get("phase") != "focus" or item.get("status") != "completed":
                continue
            stamp = item.get("completedAt") or item.get("endedAt")
            ms = parse_timestamp_ms(stamp if isinstance(stamp, str) else None)
            if ms is None:
                continue
            if local_today_iso(ms) == reference:
                rows.append((ms, item))
        rows.sort(key=lambda pair: pair[0])
        return [item for _ms, item in rows]

    def _finished_row(
        self, item: dict[str, Any], known_tasks: dict[str, dict[str, Any]]
    ) -> QWidget:
        row_widget = QWidget()
        row = QHBoxLayout(row_widget)
        row.setContentsMargins(6, 1, 6, 1)
        row.setSpacing(8)
        when_label = QLabel(self._finished_time(item))
        when_label.setObjectName("finishedWhen")
        task_id = item.get("taskId")
        fallback = self.strings.text("task.deleted" if task_id else "task.unassigned")
        title = known_tasks.get(task_id, {}).get("title", fallback) if task_id else fallback
        what_label = ElidingLabel(title)
        what_label.setObjectName("finishedWhat")
        what_label.setToolTip(title)
        mins = shown_run_minutes(counted_run_ms(item))
        long_label = QLabel(self.strings.text("duration.minutes", minutes=mins))
        long_label.setObjectName("finishedMinutes")
        row.addWidget(when_label)
        row.addWidget(what_label, 1)
        row.addWidget(long_label)
        return row_widget

    @staticmethod
    def _finished_time(item: dict[str, Any]) -> str:
        # Never show an estimated start as a fact: fall back to end time.
        raw_start = None if item.get("startEstimated") is True else item.get("startedAt")
        stamp = raw_start or item.get("completedAt") or item.get("endedAt")
        ms = parse_timestamp_ms(stamp if isinstance(stamp, str) else None)
        if ms is None:
            return ""
        return QLocale.system().toString(
            QDateTime.fromMSecsSinceEpoch(ms).time(), QLocale.FormatType.ShortFormat
        )

    def _build_today_rows(
        self,
        entries: list[dict[str, Any]],
        by_id: dict[str, str],
        summaries: dict[str, dict[str, int]],
    ) -> list[TaskRowData]:
        rows: list[TaskRowData] = []
        total = len(entries)
        for index, entry in enumerate(entries):
            tid = str(entry["taskId"])
            if tid not in by_id:
                continue
            rows.append(
                TaskRowData(
                    task_id=tid,
                    title=by_id[tid],
                    section="today",
                    finished_today=summaries.get(tid, {}).get("finished", 0),
                    estimate=entry.get("estimate"),
                    carried=bool(entry.get("carried", False)),
                    can_move_up=index > 0,
                    can_move_down=index < total - 1,
                )
            )
        return rows

    def _build_later_rows(
        self,
        entries: list[dict[str, Any]],
        by_id: dict[str, str],
        summaries: dict[str, dict[str, int]],
    ) -> list[TaskRowData]:
        rows: list[TaskRowData] = []
        for entry in entries:
            tid = str(entry["taskId"])
            if tid not in by_id:
                continue
            rows.append(
                TaskRowData(
                    task_id=tid,
                    title=by_id[tid],
                    section="later",
                    finished_today=summaries.get(tid, {}).get("finished", 0),
                    estimate=entry.get("estimate"),
                    future_day=entry.get("day"),
                )
            )
        return rows

    @staticmethod
    def _build_done_rows(
        tasks: list[dict[str, Any]],
        done_lower: set[str],
        summaries: dict[str, dict[str, int]],
    ) -> list[TaskRowData]:
        rows: list[TaskRowData] = []
        for task in tasks:
            tid = str(task.get("id") or "")
            if tid and tid.lower() in done_lower:
                rows.append(
                    TaskRowData(
                        task_id=tid,
                        title=str(task.get("title") or ""),
                        section="done",
                        finished_today=summaries.get(tid, {}).get("finished", 0),
                        estimate=None,
                    )
                )
        return rows

    def _render_done_group(self, done_rows: list[TaskRowData]) -> None:
        self.done_section.setVisible(bool(done_rows))
        if not done_rows:
            self._clear_layout(self.done_rows_layout)
            return
        self.done_toggle.setText(self.strings.plural("today.done_toggle", len(done_rows)))
        self.done_rows_widget.setVisible(self._show_done)
        if self._show_done:
            self._rebuild_row_group(self.done_rows_layout, done_rows)

    def _rebuild_row_group(
        self, layout: QVBoxLayout, rows: list[TaskRowData]
    ) -> None:
        self._clear_layout(layout)
        for data in rows:
            row = TodayTaskRow(self.strings, data, self)
            row.set_selected(data.task_id == self._selected_row_id)
            row.start_requested.connect(self.task_start_requested.emit)
            row.plan_toggled.connect(self.task_plan_toggled.emit)
            row.done_toggled.connect(self.task_done_toggled.emit)
            row.move_requested.connect(self.task_move_requested.emit)
            row.rename_requested.connect(self.task_rename_requested.emit)
            row.estimate_requested.connect(self.task_estimate_requested.emit)
            row.delete_requested.connect(self.task_delete_requested.emit)
            row.dropped_on_row.connect(self.task_dropped_on_row.emit)
            row.row_activated.connect(self._select_row)
            self._row_widgets[data.task_id] = row
            layout.addWidget(row)

    def first_today_row(self) -> TodayTaskRow | None:
        if self.today_rows_layout.count() == 0:
            return None
        widget = self.today_rows_layout.itemAt(0).widget()
        return widget if isinstance(widget, TodayTaskRow) else None

    def row_for_task(self, task_id: str) -> TodayTaskRow | None:
        row = self._row_widgets.get(task_id)
        if row is None:
            return None
        try:
            _ = row.isVisible()
            return row
        except RuntimeError:
            self._row_widgets.pop(task_id, None)
            return None

    def _select_row(self, task_id: str) -> None:
        self._selected_row_id = task_id
        for tid, row in list(self._row_widgets.items()):
            try:
                row.set_selected(tid == task_id)
            except RuntimeError:
                self._row_widgets.pop(tid, None)

    def _toggle_earlier(self) -> None:
        self._show_earlier = not self._show_earlier
        self._last_rerender()

    def _toggle_done(self) -> None:
        self._show_done = not self._show_done
        self._last_rerender()

    def _last_rerender(self) -> None:
        parent = self.window()
        render = getattr(parent, "_render", None)
        if callable(render):
            render()

    @staticmethod
    def _clear_layout(layout: QVBoxLayout) -> None:
        while layout.count():
            item = layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.setParent(None)
                widget.deleteLater()

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from PySide6.QtCore import QDateTime, QEvent, QLocale, QMargins, QObject, Qt, QTimer, Signal
from PySide6.QtGui import QPalette
from PySide6.QtWidgets import (
    QApplication,
    QBoxLayout,
    QButtonGroup,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSpinBox,
    QStyle,
    QVBoxLayout,
    QWidget,
)

from .ui_motion import reveal
from . import __version__, task_picker_row, timer_settings_placement
from .core import (
    ACTIVE_STATUSES,
    BREAK_PHASES,
    PHASES,
    TERMINAL_STATUSES,
    completed_focus_count_for_day,
    elapsed_ms,
    flow_lap_progress,
    format_flow_overtime,
    format_remaining,
    in_flow_overtime,
    long_break_progress,
    timer_for_display,
)
from .font_families import BRAND_CSS
from .break_prompt import BackToItPrompt, BreakSuggestion
from .localization import Strings
from .railway_palette import PLATFORM, PORCELAIN, SIGNAL, control_border
from .task_picker import TaskPicker
from .timer_task_dialog import TimerTaskDialog
from .timer_action_flow import TimerActionFlow
from .timer_action_labels import primary_label, skip_label
from .timer_controls_scroll import TimerControlsScroll
from .timer_dial_fit import ROUND_DIAL_SHARES
from .timer_dial_form import TimerDialForm
from .timer_view import ClockWidget, ceiling_minutes
from .wrapping_check_box import WrappingCheckBox
from .wrapping_push_button import WrappingPushButton


def _default_duration_minutes(phase: str) -> int:
    definition = PHASES.get(phase, {})
    try:
        return int(definition.get("default_minutes", 25))
    except (TypeError, ValueError):
        return 25


def _duration_minutes(settings: dict[str, Any], phase: str) -> int:
    durations = settings.get("durations") if isinstance(settings, dict) else None
    raw = durations.get(phase) if isinstance(durations, dict) else None
    try:
        minutes = int(raw) if not isinstance(raw, bool) else 0
    except (TypeError, ValueError):
        minutes = 0
    if 1 <= minutes <= 180:
        return minutes
    return _default_duration_minutes(phase)


def _default_durations_ms() -> dict[str, int]:
    return {
        phase: _default_duration_minutes(phase) * 60_000 for phase in PHASES
    }


def _coerced_durations_ms(settings: dict[str, Any]) -> dict[str, int]:
    raw = settings.get("durationsMs") if isinstance(settings, dict) else None
    raw = raw if isinstance(raw, dict) else {}
    resolved = _default_durations_ms()
    for phase in PHASES:
        try:
            value = int(raw[phase]) if not isinstance(raw.get(phase), bool) else 0
        except (KeyError, TypeError, ValueError):
            continue
        if 60_000 <= value <= 10_800_000 and value % 60_000 == 0:
            resolved[phase] = value
    return resolved


def _coerced_planned_ms(timer: dict[str, Any], fallback_ms: int) -> int:
    try:
        planned = int(timer.get("plannedDurationMs"))
    except (TypeError, ValueError):
        return max(1, fallback_ms)
    if isinstance(timer.get("plannedDurationMs"), bool) or planned <= 0:
        return max(1, fallback_ms)
    return planned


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


class TimerScreen(QWidget):
    primary_action_requested = Signal()
    command_requested = Signal(str)
    stop_sound_requested = Signal()
    skip_requested = Signal()
    phase_selected = Signal(str)
    duration_changed = Signal(str, int)
    task_selection_changed = Signal(int)
    task_creation_requested = Signal(str)
    auto_breaks_changed = Signal(bool)

    def __init__(self, strings: Strings, settings: dict[str, Any]) -> None:
        super().__init__()
        self.strings = strings
        self._status_labels_cache = self.status_labels_for(strings)
        self._task_selector_signature: tuple[Any, ...] | None = None
        self._controls_signature: tuple[Any, ...] | None = None
        self._secondary_command = "finish"
        self._observed_focus: str | None = None
        self.content_layout = QHBoxLayout(self)
        self.content_layout.setContentsMargins(0, 0, 0, 0)
        self._settings_reflow_timer = QTimer(self)
        self._settings_reflow_timer.setSingleShot(True)
        self._settings_reflow_timer.timeout.connect(self._settings_reflow)
        self._build_left_panel()
        self._build_settings_panel(settings)
        self.dial_form = TimerDialForm(self)

    def _build_left_panel(self) -> None:
        self.left_layout = QBoxLayout(QBoxLayout.Direction.TopToBottom)
        self.clock = ClockWidget(self.strings)
        # DSK-12: the dial's side of the page. The compact readout shares
        # it with the task picker.
        self.readout_layout = QVBoxLayout()
        self.readout_layout.setContentsMargins(0, 0, 0, 0)
        self.readout_layout.addWidget(self.clock, 1)
        self.break_suggestion = BreakSuggestion(self.strings)
        self.readout_layout.addWidget(self.break_suggestion)
        # DESIGN 6: the clock role shows the task name under the dial.
        self.clock_task = QLabel()
        self.clock_task.setObjectName("clockTask")
        self.clock_task.setTextFormat(Qt.TextFormat.PlainText)
        self.clock_task.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.clock_task.setWordWrap(True)
        self.clock_task.hide()
        self.readout_layout.addWidget(self.clock_task)
        self.left_layout.addLayout(self.readout_layout, 1)
        self.controls_panel = QWidget()
        self.controls_layout = QBoxLayout(
            QBoxLayout.Direction.TopToBottom, self.controls_panel
        )
        self.controls_layout.setContentsMargins(0, 0, 0, 0)
        self._controls_centered = False
        self._landscape = False
        self._compact_controls_width: int | None = None
        self.active_task_context = QLabel("")
        self.active_task_context.setObjectName("currentTask")
        self.active_task_context.setAccessibleName(
            self.strings.text("task.active_accessible")
        )
        self.active_task_context.setWordWrap(True)
        self.end_hint = QLabel()
        self.end_hint.setTextFormat(Qt.TextFormat.PlainText)
        self.end_hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.end_hint.setWordWrap(True)
        self.end_hint.hide()
        self.controls_layout.addWidget(self.end_hint)
        self.controls_layout.addWidget(self.active_task_context)
        self._build_actions()
        self.left_layout.addWidget(self.controls_panel, 0)
        self.content_layout.addLayout(self.left_layout, 3)

    def _build_actions(self) -> None:
        self.actions_layout = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        self.actions_layout.setSpacing(8)
        self.actions_layout.setContentsMargins(0, 0, 0, 0)
        self._build_task_selector()
        self._build_action_buttons()
        # iPad rule: portrait stacking in every orientation. Task picker
        # on top, primary full width, secondaries share one row below.
        # The column is width-capped and centered so wide windows keep
        # phone-like proportions instead of stretching one long strip.
        self.controls_column = QFrame()
        self.controls_column.setObjectName("controlsPanel")
        column_layout = QBoxLayout(
            QBoxLayout.Direction.TopToBottom, self.controls_column
        )
        self._full_column_margins = QMargins(10, 10, 10, 10)
        column_layout.setContentsMargins(self._full_column_margins)
        column_layout.setSpacing(8)
        self._build_focus_guidance(column_layout)
        # Idle shows skip alone; active timers swap in finish and cancel.
        # One set is always visible, so the flow never collapses. DSK-05:
        # buttons that do not fit beside each other start a new line instead
        # of widening the column into the dial.
        secondary_layout = TimerActionFlow()
        secondary_layout.setSpacing(8)
        self.secondary_actions = secondary_layout
        secondary_layout.addWidget(self.finish_button)
        secondary_layout.addWidget(self.cancel_button)
        secondary_layout.addWidget(self.skip_button)
        secondary_layout.addWidget(self.stop_sound_button)
        column_layout.addLayout(secondary_layout)
        # B1: the column scrolls so the primary action keeps its height.
        self.controls_scroll = TimerControlsScroll(
            self.controls_column,
            self.task_selector_panel,
            self.primary_button,
            self.stop_sound_button,
        )
        self.controls_scroll.column_hints_changed.connect(self._bound_controls_width)
        # Use the same capped share of the window when immersive mode hides
        # the picker. Its size hint must not decide the width of Pause.
        self.actions_layout.addWidget(self.controls_scroll, 1)
        self.controls_layout.addLayout(self.actions_layout)

    def _build_focus_guidance(self, layout: QBoxLayout) -> None:
        self.change_task = WrappingPushButton(self.strings.text("task.change"))
        self.continue_task = WrappingPushButton("")
        self.change_task.hide()
        self.continue_task.hide()
        layout.addWidget(self.task_selector_panel)
        layout.addWidget(self.primary_button)
        self.back_to_it = BackToItPrompt(self.strings)
        layout.addWidget(self.back_to_it)
        layout.addWidget(self.change_task)
        layout.addWidget(self.continue_task)
        finish_detail = self.strings.text("timer.finish_detail")
        for button in (self.finish_button, self.cancel_button):
            button.setToolTip(finish_detail)
            button.setAccessibleDescription(finish_detail)

    def _build_action_buttons(self) -> None:
        self.primary_button = WrappingPushButton(
            primary_label(self.strings, "idle", "focus")
        )
        self.primary_button.setObjectName("primaryButton")
        self.primary_button.clicked.connect(self.primary_action_requested)
        self.finish_button = WrappingPushButton(self.strings.text("status.finish"))
        self.finish_button.clicked.connect(
            lambda: self.command_requested.emit(self._secondary_command)
        )
        self.cancel_button = WrappingPushButton(self.strings.text("status.cancel"))
        self.cancel_button.setObjectName("dangerButton")
        self.cancel_button.clicked.connect(
            lambda: self.command_requested.emit("cancel")
        )
        self.skip_button = WrappingPushButton(self._skip_label(None))
        self.skip_button.setObjectName("skipButton")
        self.skip_button.clicked.connect(self.skip_requested)
        self.stop_sound_button = WrappingPushButton(self.strings.text("status.stop_sound"))
        self.stop_sound_button.clicked.connect(self.stop_sound_requested)
        self.stop_sound_button.setVisible(False)

    def _bound_controls_width(self) -> None:
        # Landscape caps the controls at the 2/5 share the dial split
        # promises; portrait caps the column at 3/5 of the screen so wide
        # windows do not stretch the buttons into one long strip. Both caps
        # are proportions of the measured widget width, never fixed pixels.
        width = self.width()
        # L3: the wrapper also holds the vertical bar when one shows.
        bar = self.controls_scroll.bar_allowance()
        column_room = self._controls_room() - bar
        self._apply_button_budgets(column_room)
        if not self.clock.compact_readout:
            self._fit_task_selector(column_room)
        column_need = self.controls_column.minimumSizeHint().width()
        measured = self._compact_controls_width
        if measured is not None and self._landscape and self.clock.compact_readout:
            # DSK-12: beside the compact readout the controls keep the
            # measured width at which every action stays on the page. A
            # shown bar takes its width from the wrapper, not the column.
            for controls, fixed in (
                (self.controls_panel, measured),
                (self.controls_scroll, measured),
                (self.controls_column, measured - bar),
            ):
                controls.setFixedWidth(fixed)
            return
        column_cap = max(column_need, self._controls_width_cap())
        panel_cap = max(column_need + bar, width * 2 // 5)
        for controls, cap in (
            (self.controls_panel, panel_cap if self._landscape else 16777215),
            (self.controls_column, column_cap),
            (self.controls_scroll, column_cap + bar),
        ):
            controls.setMinimumWidth(0)
            controls.setMaximumWidth(cap)

    def _controls_room(self) -> int:
        """C M3: width the page leaves for the controls wrapper.

        Measured from this screen's width minus what sits beside the
        controls: the settings column when shown, and in landscape the
        minimum width of the dial's side and the spacing between them.
        """
        return self._controls_room_beside(self.dial_side_minimum_width())

    def dial_side_minimum_width(self) -> int:
        """Least width of the dial's side of a landscape page."""
        return self.dial_side_width_for(self.clock.compact_readout)

    def dial_side_width_for(self, compact_readout: bool) -> int:
        """DSK-12: least width of the dial's side in one form of the dial."""
        if not compact_readout:
            return ClockWidget.round_minimum().width()
        return self.dial_form.compact_side_width()

    def room_below_readout(self, page_height: int) -> int:
        """Height a page this tall leaves on the dial's side under a
        compact readout of least height."""
        readout = self.clock.readout_minimum().height() + self.readout_layout.spacing()
        return page_height - readout

    def _controls_room_beside(self, dial_side_width: int) -> int:
        margins = self.content_layout.contentsMargins()
        room = self.width() - margins.left() - margins.right()
        settings = getattr(self, "settings_scroll", None)
        # R55-D04: Settings under the timer leave it the whole width.
        if settings is not None and timer_settings_placement.settings_beside(self):
            room -= settings.minimumWidth() + self.content_layout.spacing()
        if self._landscape:
            room -= dial_side_width + self.left_layout.spacing()
        controls = self.controls_layout.contentsMargins()
        return room - controls.left() - controls.right()

    def _apply_button_budgets(self, column_room: int) -> None:
        # C M3: a button whose one-line label is wider than the column room
        # wraps the label instead of widening the column past the page.
        # DSK-22: each secondary action may take a whole flow line, so it
        # gets the full room rather than a share of one row.
        inner = self._button_budget(column_room)
        buttons = (
            self.primary_button,
            self.finish_button,
            self.cancel_button,
            self.skip_button,
            self.stop_sound_button,
            self.change_task,
            self.continue_task,
        )
        for button in buttons:
            button.set_width_budget(inner)

    def _fit_task_selector(self, column_room: int) -> None:
        """Beside or above the round dial, the task picker's label goes
        above the picker when the controls column cannot hold the two side
        by side, as the buttons wrap their labels (C M3). Under the compact
        readout the dial form decides the arrangement."""
        panel = self.task_selector_panel
        row = task_picker_row.row_width(panel, preferred=False)
        task_picker_row.set_stacked(panel, self._button_budget(column_room) < row)

    def _button_budget(self, column_room: int) -> int:
        column_margins = self.controls_column.layout().contentsMargins()
        frame = self.controls_column.frameWidth() * 2
        return column_room - frame - column_margins.left() - column_margins.right()

    def button_budget_beside(self, dial_side_width: int) -> int:
        """DSK-12: the buttons' width budget when the dial's side is this wide."""
        bar = self.controls_scroll.bar_allowance()
        return self._button_budget(self._controls_room_beside(dial_side_width) - bar)

    @property
    def landscape(self) -> bool:
        return self._landscape

    def _controls_width_cap(self) -> int:
        """Widest the controls column grows, as a share of this screen."""
        return self.width() * 3 // 5

    def full_column_margins(self) -> QMargins:
        """Margins of the controls column before any trim."""
        return QMargins(self._full_column_margins)

    def follow_dial_form(
        self, compact_controls_width: int | None, column_overflow: int = 0
    ) -> None:
        """DSK-12: share the page between the dial's side and the controls.

        compact_controls_width is the measured width of the controls beside
        the compact readout; None when they do not sit beside it.
        column_overflow is how far the tallest controls column beside the
        compact readout is taller than the page.
        """
        self._compact_controls_width = compact_controls_width
        self._trim_column_margins(column_overflow)
        self._share_page_with_dial()

    def margins_absorb(self, column_overflow: int) -> bool:
        """Whether trimming the column margins takes up this overflow, so
        the controls show without a scroll range."""
        full = self._full_column_margins
        trim = (column_overflow + 1) // 2
        return column_overflow > 0 and trim <= min(full.top(), full.bottom()) // 2

    def _trim_column_margins(self, overflow: int) -> None:
        """DSK-12: a column a few pixels taller than the page gives them up
        from its top and bottom margins, down to half of each, instead of
        showing a scroll bar for them."""
        full = self._full_column_margins
        trim = (overflow + 1) // 2 if self.margins_absorb(overflow) else 0
        margins = QMargins(full.left(), full.top() - trim, full.right(), full.bottom() - trim)
        layout = self.controls_column.layout()
        if layout.contentsMargins() != margins:
            layout.setContentsMargins(margins)

    def _share_page_with_dial(self) -> None:
        dial, controls = 1, 0
        if self._landscape and not self.clock.compact_readout:
            dial, controls = ROUND_DIAL_SHARES
        # Beside the compact readout the controls keep their measured
        # width, and the readout and the task picker take the rest.
        self.left_layout.setStretch(0, dial)
        self.left_layout.setStretch(1, controls)
        self._bound_controls_width()

    def _build_task_selector(self) -> None:
        self.task_selector_panel = QFrame()
        self.task_selector_panel.setObjectName("taskSelector")
        # Med: no fixed maximum height; the layout size hint (font
        # metrics) drives height so localized/large fonts never clip.
        layout = QHBoxLayout(self.task_selector_panel)
        layout.setContentsMargins(8, 5, 8, 7)
        layout.setSpacing(8)
        label = QLabel(self.strings.text("task.focus").upper())
        label.setObjectName("microLabel")
        label.setWordWrap(True)
        # DSK-06: the picker's width follows the font, not a fixed minimum.
        self.task_combo = TaskPicker()
        self.task_combo.setAccessibleName(self.strings.text("task.focus"))
        self.task_dialog = TimerTaskDialog(self.strings, self)
        self.task_dialog.submitted.connect(self.task_creation_requested)
        self._previous_task_index = 0
        self.task_combo.currentIndexChanged.connect(self._task_choice)
        layout.addWidget(label)
        layout.addWidget(self.task_combo, 1)

    def _task_choice(self, index: int) -> None:
        if self.task_combo.itemData(index) != "create-task":
            self._previous_task_index = index
            self.task_selection_changed.emit(index)
            return
        previous = self.task_combo.blockSignals(True)
        self.task_combo.setCurrentIndex(self._previous_task_index)
        self.task_combo.blockSignals(previous)
        self.task_dialog.open()
        self.task_dialog.title.setFocus()

    def _build_settings_panel(self, settings: dict[str, Any]) -> None:
        self.right_panel = QFrame()
        self.right_panel.setObjectName("ticket")
        self.right_layout = QVBoxLayout(self.right_panel)
        self._build_pattern_heading()
        self._build_phase_buttons()
        self._build_duration_controls(settings)
        self.preset_button = WrappingPushButton(self.strings.text("preset.title"))
        self.right_layout.addWidget(self.preset_button)
        self._build_auto_break_controls(settings)
        self._build_alert_notice()
        self.desktop_settings_button = WrappingPushButton(self.strings.text("desktop.title"))
        self.right_layout.addWidget(self.desktop_settings_button)
        self._build_version_label()
        self.right_layout.addStretch()
        # D76: settings content scrolls instead of clipping on short
        # windows; the scroll wrapper carries the layout stretch.
        self.settings_scroll = QScrollArea()
        self.settings_scroll.setWidgetResizable(True)
        self.settings_scroll.setWidget(self.right_panel)
        self.settings_scroll.setFocusPolicy(Qt.FocusPolicy.NoFocus)  # DSK-04, R55-D02
        self.settings_scroll.setMinimumWidth(0)
        self.settings_scroll.setMaximumWidth(16777215)
        self.content_layout.addWidget(self.settings_scroll, 2)
        self.settings_scroll.hide()
        self.right_panel.hide()

    def _build_pattern_heading(self) -> None:
        label = QLabel(self.strings.text("pattern.title"))
        label.setObjectName("sectionTitle")
        label.setToolTip(self.strings.text("pattern.detail"))
        label.setAccessibleDescription(label.toolTip())
        label.setWordWrap(True)
        self.right_layout.addWidget(label)
        self.pattern_scope = QLabel("")
        self.pattern_scope.setObjectName("taskSubtitle")
        self.pattern_scope.setWordWrap(True)
        self.pattern_scope.setAccessibleName(self.strings.text("pattern.next_scope"))
        self.right_layout.addWidget(self.pattern_scope)
        self._settings_heading_labels = (label, self.pattern_scope)

    def _build_phase_buttons(self) -> None:
        self.phase_group = QButtonGroup(self)
        self.phase_group.setExclusive(True)
        self.phase_buttons: dict[str, QPushButton] = {}
        self.phase_layout = QBoxLayout(QBoxLayout.Direction.LeftToRight)
        self.phase_layout.setSpacing(5)
        for phase in PHASES:
            label = self.strings.text(f"phase.{phase}")
            button = QPushButton(label)
            button.setToolTip(label)
            button.setCheckable(True)
            button.setProperty("phase", True)
            button.clicked.connect(
                lambda checked=False, value=phase: self.phase_selected.emit(value)
            )
            self.phase_group.addButton(button)
            self.phase_buttons[phase] = button
            button.installEventFilter(self)
            self.phase_layout.addWidget(button)
        self.right_layout.addLayout(self.phase_layout)

    def _build_duration_controls(self, settings: dict[str, Any]) -> None:
        grid = QGridLayout()
        grid.setVerticalSpacing(7)
        grid.setHorizontalSpacing(7)
        self.duration_spins: dict[str, QSpinBox] = {}
        for row, phase in enumerate(PHASES):
            label_text = self.strings.text(f"phase.{phase}")
            label = QLabel(label_text)
            label.setWordWrap(True)
            spin = QSpinBox()
            spin.setAccessibleName(
                self.strings.text("pattern.duration_accessible", phase=label_text)
            )
            spin.setRange(1, 180)
            spin.setSuffix(self.strings.text("pattern.minutes_suffix"))
            spin.setValue(_duration_minutes(settings, phase))
            spin.valueChanged.connect(
                lambda value, key=phase: self.duration_changed.emit(key, value)
            )
            grid.addWidget(label, row, 0)
            grid.addWidget(spin, row, 1)
            self.duration_spins[phase] = spin
        self._duration_grid = grid
        self.right_layout.addLayout(grid)

    def _build_auto_break_controls(self, settings: dict[str, Any]) -> None:
        self.auto_breaks = WrappingCheckBox(self.strings.text("pattern.auto_breaks"))
        self.auto_breaks.setChecked(bool(settings.get("autoStartBreaks")))
        self.auto_breaks.setToolTip(self.strings.text("pattern.auto_breaks_detail"))
        self.auto_breaks.setAccessibleDescription(self.auto_breaks.toolTip())
        self.auto_breaks.toggled.connect(self.auto_breaks_changed)
        self.right_layout.addWidget(self.auto_breaks)

    def _build_alert_notice(self) -> None:
        self.alert_guarantee = QLabel(self.strings.text("pattern.alert_guarantee"))
        self.alert_guarantee.setObjectName("privacyNotice")
        self.alert_guarantee.setWordWrap(True)
        self.alert_guarantee.setAccessibleName(
            self.strings.text("pattern.alert_accessible")
        )
        self.right_layout.addWidget(self.alert_guarantee)

    def _build_version_label(self) -> None:
        self.version_label = QLabel(
            self.strings.text("pattern.version", version=__version__)
        )
        self.version_label.setObjectName("taskSubtitle")
        self.version_label.setWordWrap(True)
        self.right_layout.addWidget(self.version_label)

    def set_settings_visible(self, visible: bool) -> None:
        self.right_panel.setVisible(visible)
        if hasattr(self, "settings_scroll"):
            self.settings_scroll.setVisible(visible)
        reveal(self.right_panel if visible else self.controls_column)
        # C M3: the settings column takes width from the controls.
        self._bound_controls_width()
        self.dial_form.schedule()
        # R55-D04: the reflow then puts Settings beside or under the timer.
        self._schedule_settings_reflow()

    def apply_responsive_layout(self, *, landscape: bool, compact: bool) -> None:
        # Landscape: dial left, controls right (vertically centered).
        # Portrait: stacked column, controls pinned under the dial.
        if landscape:
            self.left_layout.setDirection(QBoxLayout.Direction.LeftToRight)
            self._landscape = True
            if not self._controls_centered:
                self.controls_layout.insertStretch(0, 1)
                self.controls_layout.addStretch(1)
                self._controls_centered = True
        else:
            self.left_layout.setDirection(QBoxLayout.Direction.TopToBottom)
            self._landscape = False
            if self._controls_centered:
                self.controls_layout.takeAt(0)
                self.controls_layout.takeAt(self.controls_layout.count() - 1)
                self._controls_centered = False
        self.content_layout.setSpacing(12 if compact else 22)
        self.left_layout.setSpacing(6 if compact else 10)
        self.readout_layout.setSpacing(self.left_layout.spacing())
        self._share_page_with_dial()
        self.dial_form.schedule()
        margin = 12 if compact else 18
        self.right_layout.setContentsMargins(margin, margin, margin, margin)
        self.right_layout.setSpacing(7 if compact else 12)
        need_row, need_stack, need_content = self._measured_settings_needs()
        base_min = max(need_stack, need_content)
        base_max = max(base_min, need_row)
        extra = self._settings_scroll_extra()
        self.right_panel.setMinimumWidth(base_min)
        self.right_panel.setMaximumWidth(base_max)
        if hasattr(self, "settings_scroll"):
            self.settings_scroll.setMinimumWidth(base_min + extra)
            self.settings_scroll.setMaximumWidth(base_max + extra)
        self._settings_base_min = base_min
        self._settings_base_max = base_max
        self._settings_imposed_min = base_min
        self._schedule_settings_reflow()

    def _schedule_settings_reflow(self) -> None:
        # R50-D03: changeEvent/resizeEvent run inside Qt event propagation,
        # where synchronous layout mutation aborts on some Qt releases.
        # Coalesce through the event loop like the task row resize timer.
        if not self._settings_reflow_timer.isActive():
            self._settings_reflow_timer.start()

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if event.type() in (
            QEvent.Type.FontChange,
            QEvent.Type.StyleChange,
            QEvent.Type.LayoutRequest,
        ):
            buttons = getattr(self, "phase_buttons", None) or {}
            if watched in buttons.values():
                self._schedule_settings_reflow()
        return super().eventFilter(watched, event)

    def _settings_chrome(self) -> int:
        panel = getattr(self, "right_panel", None)
        margins = self.right_layout.contentsMargins()
        chrome = margins.left() + margins.right()
        if panel is not None:
            outer = panel.contentsMargins()
            chrome += outer.left() + outer.right()
        return chrome

    def _duration_row_need(self) -> int:
        grid = getattr(self, "_duration_grid", None)
        if grid is None:
            return 0
        spacing = grid.horizontalSpacing()
        if spacing < 0:
            spacing = grid.verticalSpacing()
        if spacing < 0:
            spacing = 0
        need = 0
        for row in range(grid.rowCount()):
            label = grid.itemAtPosition(row, 0).widget()
            spin = grid.itemAtPosition(row, 1).widget()
            if label is None or spin is None:
                continue
            row_need = label.minimumSizeHint().width()
            row_need += spin.minimumSizeHint().width()
            need = max(need, row_need)
        return need + spacing if need else 0

    def _measured_settings_needs(self) -> tuple[int, int, int]:
        hints = [b.minimumSizeHint().width() for b in self.phase_buttons.values()]
        chrome = self._settings_chrome()
        layout = getattr(self, "phase_layout", None)
        spacing = layout.spacing() if layout is not None else 0
        need_row = sum(hints) + spacing * max(0, len(hints) - 1) + chrome
        need_stack = (max(hints) if hints else 0) + chrome
        need_content = self._settings_content_need() + chrome
        return need_row, need_stack, need_content

    def _sync_spin_minima(self) -> None:
        for spin in getattr(self, "duration_spins", {}).values():
            hint = spin.minimumSizeHint().width()
            if spin.minimumWidth() != hint:
                spin.setMinimumWidth(hint)

    def _settings_reflow(self) -> None:
        layout = getattr(self, "phase_layout", None)
        scroll = getattr(self, "settings_scroll", None)
        panel = getattr(self, "right_panel", None)
        if layout is None or scroll is None or panel is None:
            return
        if not getattr(self, "phase_buttons", None):
            return
        self._sync_spin_minima()
        need_row, need_stack, need_content = self._measured_settings_needs()
        if not self.phase_buttons:
            return
        base = getattr(self, "_settings_base_min", panel.minimumWidth())
        stack = self._reflow_avail(panel, scroll, base) < need_row
        want = QBoxLayout.Direction.TopToBottom if stack else QBoxLayout.Direction.LeftToRight
        if layout.direction() != want:
            layout.setDirection(want)
        phase_need = max(base, need_stack) if stack else base
        self._apply_reflow_widths(panel, scroll, max(phase_need, need_content))
        # R55-D04: placed once the panel's least width is known.
        if timer_settings_placement.place_settings(self):
            self._bound_controls_width()
            self.dial_form.schedule()

    def _settings_content_need(self) -> int:
        # R51-D03: phase buttons alone do not size headings, detail, or
        # duration rows. Wrapped labels report a small minimum width.
        # Duration need is measured per row as label hint plus spin
        # hint so Windows font metrics cannot overflow a fixed width.
        # Single-line controls report their full text width; the
        # auto-breaks checkbox wraps and reports its widest word (R54-D17).
        # Every direct settings child is measured so longer fonts never
        # hide behind a horizontal scrollbar.
        # No fixed width is added here.
        needs = []
        for label in getattr(self, "_settings_heading_labels", ()):
            needs.append(label.minimumSizeHint().width())
        needs.append(self._duration_row_need())
        layout = getattr(self, "right_layout", None)
        if layout is not None:
            for index in range(layout.count()):
                widget = layout.itemAt(index).widget()
                if widget is not None and widget not in (self.desktop_settings_button, self.preset_button):
                    needs.append(widget.minimumSizeHint().width())
        # Wrap the desktop action within the other controls' measured width.
        action = self.desktop_settings_button
        self.preset_button.set_width_budget(max(needs))
        needs.append(self.preset_button.minimumSizeHint().width())
        action.set_width_budget(max(needs))
        return max(*needs, action.minimumSizeHint().width())

    def _reflow_avail(self, panel: QFrame, scroll: QScrollArea, base: int) -> int:
        avail = panel.width() or (scroll.viewport().width() if scroll.isVisible() else 0) or panel.maximumWidth()
        imposed = getattr(self, "_settings_imposed_min", base)
        if imposed > base and avail <= imposed + 2:
            # Width still carries our own grown minimum from a child-only
            # style change. Judge the row against the base width so shrink
            # restores the stack instead of squeezing a stale row.
            return base
        return avail

    def _settings_scroll_extra(self) -> int:
        # The panel lives inside a scroll area whose vertical scrollbar
        # and frame consume viewport width. The scroll wrapper minimum
        # carries that measured chrome so the viewport still fits the
        # panel minimum instead of opening a horizontal scrollbar.
        # R55-D04: the bar's own width, not the style's scroll bar extent;
        # the style sheet draws a wider bar, and the panel scrolled
        # sideways by the difference.
        scroll = getattr(self, "settings_scroll", None)
        if scroll is None:
            return 0
        try:
            frame = scroll.frameWidth()
            transient = scroll.style().styleHint(
                QStyle.StyleHint.SH_ScrollBar_Transient, None, scroll
            )
            bar = 0 if transient else scroll.verticalScrollBar().sizeHint().width()
        except RuntimeError:
            return 0
        return frame * 2 + bar

    def _apply_reflow_widths(self, panel: QFrame, scroll: QScrollArea, need_min: int) -> None:
        extra = self._settings_scroll_extra()
        if panel.minimumWidth() != need_min:
            panel.setMinimumWidth(need_min)
        if scroll.minimumWidth() != need_min + extra:
            scroll.setMinimumWidth(need_min + extra)
        self._settings_imposed_min = need_min
        base_max = getattr(self, "_settings_base_max", panel.maximumWidth())
        if panel.maximumWidth() < need_min:
            panel.setMaximumWidth(need_min)
            scroll.setMaximumWidth(need_min + extra)
        elif need_min <= base_max:
            if panel.maximumWidth() > base_max:
                panel.setMaximumWidth(base_max)
            if scroll.maximumWidth() > base_max + extra:
                scroll.setMaximumWidth(base_max + extra)

    def showEvent(self, event: Any) -> None:
        super().showEvent(event)
        self.dial_form.settle_if_pending()

    def changeEvent(self, event: Any) -> None:
        super().changeEvent(event)
        if event.type() in (QEvent.Type.FontChange, QEvent.Type.ApplicationFontChange, QEvent.Type.StyleChange, QEvent.Type.LayoutDirectionChange):
            self._schedule_settings_reflow()
            self.dial_form.schedule()

    def resizeEvent(self, event: Any) -> None:
        super().resizeEvent(event)
        self._bound_controls_width()
        self._schedule_settings_reflow()
        self.dial_form.schedule()

    def render(
        self,
        source_timer: dict[str, Any],
        *,
        selected_phase: str,
        settings: dict[str, Any],
        now_ms: int,
        history: list[dict[str, Any]],
        tasks: list[dict[str, Any]],
        known_tasks: dict[str, dict[str, Any]],
        mutations_enabled: bool,
        sound_active: bool,
    ) -> TimerRenderState:
        state = self.presentation(
            source_timer,
            selected_phase=selected_phase,
            settings=settings,
            now_ms=now_ms,
        )
        self.render_clock(state, history)
        self.render_task_selector(
            state.display_timer,
            state.active,
            selected_phase=selected_phase,
            settings=settings,
            tasks=tasks,
            known_tasks=known_tasks,
            mutations_enabled=mutations_enabled,
        )
        self.render_controls(
            state,
            selected_phase=selected_phase,
            mutations_enabled=mutations_enabled,
            sound_active=sound_active,
        )
        return state

    @staticmethod
    def presentation(
        source_timer: dict[str, Any],
        *,
        selected_phase: str,
        settings: dict[str, Any],
        now_ms: int,
        preview_phase: str | None = None,
        break_duration_ms: int | None = None,
    ) -> TimerRenderState:
        status = source_timer.get("status", "idle")
        display_phase = (
            preview_phase if preview_phase in PHASES else selected_phase
        )
        if display_phase not in PHASES:
            display_phase = "focus"
        durations_ms = _coerced_durations_ms(settings)
        if (
            break_duration_ms is not None
            and display_phase in BREAK_PHASES
            and status in {"idle", "completed"}
        ):
            durations_ms = {**durations_ms, display_phase: break_duration_ms}
        timer = timer_for_display(
            source_timer,
            display_phase,
            durations_ms,
        )
        if status == "idle" and display_phase in BREAK_PHASES and break_duration_ms is not None:
            timer = {**timer, "plannedDurationMs": break_duration_ms}
        try:
            elapsed = elapsed_ms(timer, now_ms)
        except (TypeError, ValueError):
            elapsed = 0
        if status == "cancelled":
            elapsed = 0
        planned = _coerced_planned_ms(timer, durations_ms[display_phase])
        return TimerRenderState(
            source_timer,
            timer,
            status,
            elapsed,
            planned,
            max(0, planned - elapsed),
            now_ms,
        )

    def render_end_hint(
        self, state: TimerRenderState, destination: str | None, summary: str = ""
    ) -> None:
        end = self._end_time(state, destination)
        hint = "\n".join(line for line in (summary, end) if line)
        if self.end_hint.text() != hint:
            self.end_hint.setText(hint)
        self.end_hint.setVisible(bool(hint))

    def _end_time(self, state: TimerRenderState, destination: str | None) -> str:
        if state.status != "running" or state.remaining <= 0 or state.now_ms is None:
            return ""
        now = QDateTime.fromMSecsSinceEpoch(state.now_ms)
        end = now.addMSecs(state.remaining)
        time = QLocale.system().toString(end.time(), QLocale.FormatType.ShortFormat)
        if destination in {"short_break", "long_break"} and now.date() == end.date():
            phase = self.strings.text(f"phase.{destination}")
            hint = self.strings.text("timer.ends_at_next", time=time, phase=phase)
        else:
            hint = self.strings.text("timer.ends_at", time=time)
        return hint

    def render_clock(
        self,
        state: TimerRenderState,
        history: list[dict[str, Any]],
        *,
        focus_count: int | None = None,
    ) -> None:
        labels = self.status_labels()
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
            labels.get(state.status, state.status),
            state.display_progress,
            ceiling_minutes(state.display_timer.get("plannedDurationMs", state.planned)),
            dots=progress,
            phase_id=state.display_phase_id,
            ended=state.status in TERMINAL_STATUSES,
        )
        if changed and self._observed_focus and any(
            item.get("timerId") == self._observed_focus
            and item.get("phase") == "focus" and item.get("status") == "completed"
            for item in history
        ):
            self._observed_focus = None
            self.clock.celebrate_focus()
        # History can arrive after the next interval has already started.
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
        signature = (
            state.status,
            state.display_timer["phase"],
            state.active,
            state.in_flow,
            selected_phase,
            mutations_enabled,
            sound_active,
            skip_destination,
        )
        if signature == self._controls_signature and all(
            button.isChecked() == (phase == selected_phase)
            for phase, button in self.phase_buttons.items()
        ):
            return
        self._controls_signature = signature
        reveal(self.controls_column)
        reveal(self.right_panel)
        self.primary_button.setText(
            primary_label(self.strings, state.status, selected_phase, in_flow=state.in_flow)
        )
        self.primary_button.setEnabled(
            mutations_enabled and state.status in {"idle"} | ACTIVE_STATUSES | TERMINAL_STATUSES
        )
        self._render_secondary_actions(
            state, mutations_enabled=mutations_enabled, sound_active=sound_active,
            skip_destination=skip_destination,
        )
        self._render_pattern_controls(state.active, selected_phase, mutations_enabled)

    def _render_pattern_controls(
        self, active: bool, selected_phase: str, mutations_enabled: bool
    ) -> None:
        for spin in self.duration_spins.values():
            spin.setEnabled(mutations_enabled)
        for phase, button in self.phase_buttons.items():
            button.setChecked(phase == selected_phase)
            button.setEnabled(mutations_enabled)
        self.preset_button.setEnabled(mutations_enabled)
        self.auto_breaks.setEnabled(mutations_enabled)
        self.pattern_scope.setText(self.strings.text("pattern.next_scope") if active else "")

    def _render_secondary_actions(
        self,
        state: TimerRenderState,
        *,
        mutations_enabled: bool,
        sound_active: bool,
        skip_destination: str | None,
    ) -> None:
        # Idle boards offer a skip; active timers offer finish and cancel.
        # In flow overtime, Finish moves to the primary button and Pause/Resume
        # takes the secondary slot.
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
        self.skip_button.setText(self._skip_label(skip_destination))
        self.skip_button.setEnabled(
            mutations_enabled and skip_destination in PHASES
        )
        self.stop_sound_button.setVisible(sound_active)
        self.stop_sound_button.setEnabled(sound_active)

    def _skip_label(self, destination: str | None) -> str:
        return skip_label(self.strings, destination)

    @staticmethod
    def status_labels_for(strings: Strings) -> dict[str, str]:
        labels = {
            value: strings.text(f"status.rail.{value}")
            for value in (
                "idle",
                "running",
                "paused",
                "cancelled",
                "superseded",
            )
        }
        # Finished timers read back as idle on the rail board.
        labels["completed"] = strings.text("status.rail.idle")
        return labels

    def status_labels(self) -> dict[str, str]:
        cached = getattr(self, "_status_labels_cache", None)
        if cached is not None:
            return cached
        return self.status_labels_for(self.strings)

    def render_task_selector(
        self,
        timer: dict[str, Any],
        active: bool,
        *,
        selected_phase: str,
        settings: dict[str, Any],
        tasks: list[dict[str, Any]],
        known_tasks: dict[str, dict[str, Any]],
        mutations_enabled: bool,
    ) -> None:
        del selected_phase
        focus = active and timer.get("phase") == "focus"
        self.change_task.setVisible(focus and self.task_selector_panel.isHidden())
        selected_task_id = (timer.get("taskId") if focus
                            else settings.get("selectedTaskId"))
        if self.active_task_context.text():
            self.active_task_context.setText("")
        if not self.active_task_context.isHidden():
            self.active_task_context.setVisible(False)
        choices = self._task_choices(tasks, known_tasks, selected_task_id)
        signature = self._selector_state(
            selected_task_id,
            choices,
            mutations_enabled,
        )
        if signature == self._task_selector_signature:
            return
        self._task_selector_signature = signature
        self._populate_task_selector(choices, selected_task_id)
        self._configure_task_selector(mutations_enabled)
        reveal(self.controls_column)

    def invalidate_task_selector(self) -> None:
        self._task_selector_signature = None

    def _task_choices(
        self,
        tasks: list[dict[str, Any]],
        known_tasks: dict[str, dict[str, Any]],
        selected_task_id: str | None,
    ) -> list[dict[str, Any]]:
        choices = list(tasks)
        if selected_task_id and not any(
            task["id"] == selected_task_id for task in choices
        ):
            choices.append(
                known_tasks.get(selected_task_id)
                or {
                    "id": selected_task_id,
                    "title": self.strings.text("task.deleted"),
                }
            )
        return choices

    @staticmethod
    def _selector_state(
        selected_task_id: str | None,
        choices: list[dict[str, Any]],
        mutations_enabled: bool,
    ) -> tuple[Any, ...]:
        return (
            selected_task_id,
            mutations_enabled,
            tuple((task["id"], task["title"]) for task in choices),
        )

    def _populate_task_selector(
        self,
        choices: list[dict[str, Any]],
        selected_task_id: str | None,
    ) -> None:
        self.task_combo.blockSignals(True)
        self.task_combo.clear()
        self.task_combo.add_choice(self.strings.text("task.none"), None)
        selected_index = 0
        for task in choices:
            self.task_combo.add_choice(task["title"], task["id"])
            index = self.task_combo.count() - 1
            if task["id"] == selected_task_id:
                selected_index = index
        self.task_combo.add_choice(self.strings.text("task.new"), "create-task")
        self._previous_task_index = selected_index
        self.task_combo.setCurrentIndex(selected_index)
        self.task_combo.blockSignals(False)

    def _configure_task_selector(
        self,
        mutations_enabled: bool,
    ) -> None:
        self.task_combo.setEnabled(mutations_enabled)
        self.task_combo.setAccessibleName(self.strings.text("task.focus"))
        self.task_combo.set_hint(self.strings.text("task.retarget_hint"))

    def refresh_duration_spins(self, settings: dict[str, Any]) -> None:
        for phase, spin in self.duration_spins.items():
            previous = spin.blockSignals(True)
            spin.setValue(_duration_minutes(settings, phase))
            spin.blockSignals(previous)

    def refresh_auto_breaks(self, settings: dict[str, Any]) -> None:
        previous = self.auto_breaks.blockSignals(True)
        self.auto_breaks.setChecked(bool(settings.get("autoStartBreaks")))
        self.auto_breaks.blockSignals(previous)

    @staticmethod
    def stylesheet(palette: QPalette | None = None) -> str:
        return """
        QPushButton[phase="true"]:checked { background: @platform; color: @porcelain; border-bottom: 5px solid @signal; }
        QPushButton[phase="true"]:checked:disabled { background: palette(midlight); color: palette(window-text); border-color: palette(dark); border-bottom: 5px solid @border; }
        QFrame#controlsPanel { background: palette(base); border: 2px solid @border; border-radius: 18px; }
        QPushButton#skipButton:hover { background: palette(midlight); }
        QScrollArea#timerControlsScroll, QScrollArea#timerControlsScroll > QWidget { background: transparent; }
        QFrame#taskSelector { background: palette(base); border: 2px solid @border; border-radius: 9px; }
        QSpinBox { font-family: @brand; background: palette(base); color: palette(text); border: 2px solid @border; padding: 2px 6px; }
        QCheckBox { spacing: 8px; }
        """.replace("@brand", BRAND_CSS).replace("@platform", PLATFORM).replace("@porcelain", PORCELAIN).replace("@signal", SIGNAL).replace(
            "@border", control_border((palette or QApplication.palette()))
        )

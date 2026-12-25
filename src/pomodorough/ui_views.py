from __future__ import annotations

import html
import re
import sqlite3
import time
from datetime import date
from typing import Any

from PySide6.QtCore import QEvent, QPropertyAnimation, QSize, Qt, QTimer
from PySide6.QtGui import QAction, QIcon, QKeySequence, QMouseEvent, QPalette, QShortcut
from PySide6.QtWidgets import (
    QApplication,
    QAbstractButton,
    QComboBox,
    QFrame,
    QGraphicsOpacityEffect,
    QHBoxLayout,
    QLineEdit,
    QPlainTextEdit,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QStackedWidget,
    QStyle,
    QVBoxLayout,
    QWidget,
)

from .ui_motion import PageFade, motion_enabled, reveal
from .account_resolution_controller import build_account_presentation
from .arrivals_screen import ArrivalsScreen
from .core import _local_tz_signature, completed_focus_count_for_day, format_remaining, parse_timestamp_ms
from .desktop_settings import DesktopSettings
from .duration_presets import DurationPresets
from .floating_timer import FloatingTimer
from .session_summary import credit_text, credited_focus
from .settings_button import SettingsButton
from .sync_attention_window import SyncAttentionWindowMixin
from .break_night_window import BreakNightWindowMixin
from .break_return_window import BreakReturnWindowMixin
from .device_role import DEFAULT_ROLE
from .device_role_window import DeviceRoleWindowMixin
from .font_families import BRAND_CSS
from .network_screen import PRIVACY_POLICY_URL as PRIVACY_POLICY_URL, NetworkScreen
from .screen_navigation import ScreenNavigation as ScreenNavigation
from .railway_palette import (
    DANGER,
    PLATFORM,
    PLATFORM_DEEP,
    MUTED,
    PORCELAIN,
    SIGNAL,
    STEEL,
    TICKET,
    TRACK,
    band_colors,
    control_border,
    danger_text,
    placeholder_text,
    signal_accent,
)
from .secure_store import SecureStoreError, should_capture_secure_store_error
from .sentry_monitoring import (
    capture_exception,
    note_clock_recovery,
    note_room_read_recovery,
    should_capture_clock_failure,
    should_capture_room_read_failure,
)
from .shared_core import SharedCoreError
from .sync_route import sync_route_active
from .task_undo_lifetime import TaskUndoLifetime
from .tasks_page import TasksPage
from .tasks_screen import TasksScreen
from .timer_dock import TimerDock
from .timer_screen import TimerRenderState, TimerScreen
from .typed_start_window import TypedStartWindowMixin
from .wrapping_push_button import WrappingPushButton

_BASE_APP_PT = 9.0


def _app_font_scale() -> float:
    try:
        app = QApplication.instance()
        if app is not None and app.font().pointSizeF() > 0:
            return float(app.font().pointSizeF()) / _BASE_APP_PT
    except RuntimeError:
        pass
    return 1.0


class PageStack(QStackedWidget):
    """Page area that gives way to the header in a short window.

    A box layout takes the minimum of a height-for-width item from its
    content and ignores the minimum set on the widget. Reporting no
    height-for-width lets the header fit set how short the page may get.
    """

    def __init__(self) -> None:
        super().__init__()
        self.fade = PageFade(self)

    def show_page(self, index: int) -> None:
        if self.currentIndex() == index:
            return
        self.setCurrentIndex(index)
        self.fade.start()

    def hasHeightForWidth(self) -> bool:
        return False


def _railway_stylesheet(palette: QPalette | None = None) -> str:
    """Use the system theme for large surfaces and keep selected tabs distinct."""
    band, ink = band_colors(palette or QApplication.palette())
    muted = STEEL if band == PLATFORM else MUTED
    ring = TICKET if band == PLATFORM else "@signal"
    return (
        f"QWidget#headerBand, QFrame#timerDock {{ background: {band}; border-radius: 15px; }}\n"
        # Quiet sync: the one message wears the ticket colour; dark ink keeps
        # well over 4.5:1 on it in both themes.
        f"QFrame#syncAttention {{ background: {TICKET}; border-radius: 15px; }}\n"
        f"QFrame#syncAttention QLabel {{ color: {TRACK}; }}\n"
        "QScrollArea#navScroll, QScrollArea#navScroll > QWidget > QWidget { background: transparent; }\n"
        # Qt paints a native bevel when background and border are both
        # transparent, so the idle tab wears the band color as its border.
        f'QPushButton[screen="true"] {{ background: {band}; color: {ink}; border: 2px solid {band}; border-left: 4px solid {band}; }}\n'
        f'QPushButton[screen="true"]:hover {{ border-color: {muted}; }}\n'
        f'QPushButton[screen="true"]:checked {{ background: {PLATFORM_DEEP}; color: {TICKET}; border-color: {PLATFORM_DEEP}; border-left-color: {SIGNAL}; }}\n'
        f'QPushButton[screen="true"]:disabled {{ background: {band}; color: {muted}; border-color: {band}; border-left-color: {band}; }}\n'
        f'QPushButton[screen="true"]:checked:disabled {{ background: {PLATFORM_DEEP}; color: {STEEL}; border-color: {PLATFORM_DEEP}; border-left-color: {STEEL}; }}\n'
        f'QPushButton[screen="true"]:focus {{ border-color: {ring}; }}\n'
        # The collapsed navigation names the current screen, so it wears
        # the current-tab colors. An ID rule outranks the :focus rule above.
        f"QPushButton#navigationMenuButton {{ background: {PLATFORM_DEEP}; color: {TICKET}; border-color: {PLATFORM_DEEP}; border-left-color: {SIGNAL}; }}\n"
        f"QPushButton#navigationMenuButton:focus {{ border-color: {ring}; border-left-color: {SIGNAL}; }}\n"
        f"QToolButton#settingsButton {{ background: transparent; color: {ink}; border: 2px solid transparent; }}\n"
        f"QToolButton#settingsButton:hover {{ border-color: {muted}; }}\n"
        f"QToolButton#settingsButton:checked {{ background: {PLATFORM_DEEP}; color: {TICKET}; }}\n"
        f"QToolButton#settingsButton:disabled {{ background: transparent; color: {muted}; border-color: transparent; }}\n"
        f"QToolButton#settingsButton:checked:disabled {{ background: {PLATFORM_DEEP}; color: {STEEL}; }}\n"
        f"QToolButton#settingsButton:focus {{ border-color: {ring}; }}\n"
        f"QPushButton#accountButton {{ background: transparent; color: {ink}; border-color: {muted}; }}\n"
        f"QPushButton#accountButton:disabled {{ background: transparent; color: {muted}; border-color: {PLATFORM_DEEP}; }}\n"
        f"QPushButton#accountButton:hover {{ border-color: {ring}; }}\n"
        f"QPushButton#accountButton:focus {{ border: 3px solid {ring}; }}\n"
        f"QFrame#timerDock QLabel {{ color: {ink}; }}\n"
        f"QPushButton#primaryButton, QPushButton#dockToggle {{ background: {TICKET}; color: {TRACK}; border-color: {TRACK}; }}\n"
        # ID rules outrank the generic :focus rule, so these two buttons
        # name their own focus border. Coral is below 3:1 against DANGER.
        "QPushButton#dockToggle:focus, QPushButton#dockToggle:hover, QPushButton#primaryButton:hover, QPushButton#primaryButton:focus { border-color: @signal; }\n"
        "QPushButton#dangerButton:focus { border-color: palette(text); }\n"
        # DSK-11: the label colour follows the palette (see danger_text). The
        # border keeps DANGER so the focus ring still differs from it.
        f"QPushButton#dangerButton {{ color: @danger; border-color: {DANGER}; }}\n"
        f"QPushButton#dangerButton:hover {{ background: {DANGER}; color: {PORCELAIN}; }}\n"
    )


class MainWindowViewMixin(
    SyncAttentionWindowMixin, BreakNightWindowMixin, BreakReturnWindowMixin,
    DeviceRoleWindowMixin, TypedStartWindowMixin,
):
    def _build_ui(self) -> None:
        root = QWidget()
        root.setObjectName("root")
        self.setCentralWidget(root)
        self.outer_layout = QVBoxLayout(root)
        self._build_break_night()
        self._build_header()
        self._build_sync_attention()
        self._build_pages()
        self._connect_screen_signals()
        self._build_typed_start()
        self._build_break_return()
        self._build_device_role()
        self._build_shortcuts()
        self.notice.connect(self._show_notice)
        self._refresh_stylesheet()
        self._apply_responsive_layout()

    def _build_header(self) -> None:
        # The header is a platform-navy band: navigation, settings and the
        # account action share its background in both themes.
        band = QWidget()
        band.setObjectName("headerBand")
        band.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self._header_band = band
        self._band_layout = QVBoxLayout(band)
        self._band_layout.setContentsMargins(0, 0, 0, 0)
        self._band_layout.setSpacing(0)
        header = QHBoxLayout()
        header.setContentsMargins(14, 10, 14, 10)
        self._header_layout = header
        self.navigation = ScreenNavigation(self.strings, self)
        self.screen_group = self.navigation.group
        self.screen_buttons = self.navigation.buttons
        # R52-D05: a frameless wrapper keeps the navigation from overlapping
        # the header actions. Since UX round 2 B1 the navigation collapses
        # into its menu instead of overflowing, so the bars stay off.
        self._nav_scroll = QScrollArea()
        self._nav_scroll.setObjectName("navScroll")
        self._nav_scroll.setFocusPolicy(Qt.FocusPolicy.NoFocus)  # DSK-04
        self._nav_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._nav_scroll.setWidgetResizable(True)
        # R52-D05: QScrollArea reports a fixed 88x88 minimum of its own.
        # Height follows the header (same as the bare nav widget before).
        self._nav_scroll.setSizePolicy(
            QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Ignored
        )
        self._nav_scroll.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self._nav_scroll.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self._nav_scroll.setWidget(self.navigation)
        header.addWidget(self._nav_scroll)
        header.addStretch()
        self._build_header_actions(header)
        self._band_layout.addLayout(header)
        self.outer_layout.addWidget(band)

    def _build_header_actions(self, header: QHBoxLayout) -> None:
        self._timer_running = False
        self._restore_settings = False
        self.settings_button = SettingsButton()
        self.settings_button.setObjectName("settingsButton")
        self.settings_button.setCheckable(True)
        self.settings_button.setMinimumSize(40, 40)
        self.settings_button.setIconSize(QSize(28, 28))
        icon = QIcon.fromTheme("settings-configure")
        if icon.isNull():
            self.settings_button.setText("⚙")
            self.settings_button.setToolButtonStyle(
                Qt.ToolButtonStyle.ToolButtonTextOnly
            )
        else:
            self.settings_button.setIcon(icon)
            self.settings_button.setToolButtonStyle(
                Qt.ToolButtonStyle.ToolButtonIconOnly
            )
        label = self.strings.text("status.settings_show")
        self.settings_button.setToolTip(label)
        self.settings_button.setAccessibleName(label)
        self.settings_button.toggled.connect(self._settings_toggled)
        # DSK-14: without a width budget the button never wraps; it drops the
        # style sheet's explicit min-width, so the header cannot squeeze the
        # label below its size hint.
        self.account_button = WrappingPushButton(self.strings.text("account.sign_in"))
        self.account_button.setObjectName("accountButton")
        self.account_button.clicked.connect(self._account_action)
        header.addWidget(self.settings_button)
        header.addWidget(self.account_button)

    def _build_pages(self) -> None:
        self.page_stack = PageStack()
        self.timer_screen = TimerScreen(self.strings, self.settings)
        self.tasks_screen = TasksScreen(
            self.strings,
            preferences_path=self.store.path.parent / "task_board.ini",
        )
        self.tasks_page = TasksPage(self.tasks_screen)
        self.arrivals_screen = ArrivalsScreen(self.strings, self.store.device_id)
        self.network_screen = NetworkScreen(self.strings, self.replication_mode)
        for screen in self._screens():
            self.page_stack.addWidget(screen)
        self.outer_layout.addWidget(self.page_stack, 1)
        self.timer_dock = TimerDock(self.screen_buttons[0].accessibleName())
        self.outer_layout.addWidget(self.timer_dock)
        self.task_undo_lifetime = TaskUndoLifetime(
            self, self.page_stack, self.tasks_page
        )
        self._expose_timer_seams()
        self._expose_tasks_seams()
        self._expose_arrivals_seams()
        self._expose_network_seams()

    def _screens(self) -> tuple[QWidget, ...]:
        return (
            self.timer_screen,
            self.tasks_page,
            self.arrivals_screen,
            self.network_screen,
        )

    def _expose_timer_seams(self) -> None:
        self.timer_page = self.timer_screen
        names = (
            "content_layout",
            "left_layout",
            "clock",
            "active_task_context",
            "actions_layout",
            "task_selector_panel",
            "task_combo",
            "primary_button",
            "finish_button",
            "cancel_button",
            "stop_sound_button",
            "skip_button",
            "right_panel",
            "settings_scroll",
            "right_layout",
            "pattern_scope",
            "phase_group",
            "phase_buttons",
            "duration_spins",
            "auto_breaks",
            "alert_guarantee",
        )
        for name in names:
            setattr(self, name, getattr(self.timer_screen, name))

    def _expose_tasks_seams(self) -> None:
        for name in (
            "task_totals",
            "task_input",
            "add_task_button",
            "task_table",
            "tasks_empty",
        ):
            setattr(self, name, getattr(self.tasks_screen, name))

    def _expose_arrivals_seams(self) -> None:
        self.arrivals_page = self.arrivals_screen
        for name in (
            "history_scope",
            "history_count",
            "history_list",
            "device_label",
        ):
            setattr(self, name, getattr(self.arrivals_screen, name))

    def _expose_network_seams(self) -> None:
        self.network_page = self.network_screen
        names = (
            "network_status",
            "replication_mode_combo",
            "privacy_policy_button",
            "delete_account_button",
            "network_unavailable",
            "iroh_first_room_guidance",
            "iroh_panel",
            "room_name_input",
            "create_room_button",
            "invite_input",
            "join_room_button",
            "invite_output",
            "copy_invite_button",
            "refresh_invite_button",
            "sync_iroh_button",
            "leave_room_button",
            "network_details",
        )
        for name in names:
            setattr(self, name, getattr(self.network_screen, name))

    def _connect_screen_signals(self) -> None:
        self.navigation.screen_requested.connect(self._show_screen)
        self.timer_dock.clock.clicked.connect(lambda: self._show_screen(0))
        self.timer_dock.toggle.clicked.connect(self._toggle_docked_timer)
        timer = self.timer_screen
        timer.primary_action_requested.connect(self._primary_action)
        timer.command_requested.connect(self._issue)
        timer.stop_sound_requested.connect(self._stop_sound)
        timer.skip_requested.connect(self._skip_phase)
        timer.phase_selected.connect(self._select_phase)
        timer.duration_changed.connect(self._duration_changed)
        timer.task_selection_changed.connect(self._task_selection_changed)
        timer.task_creation_requested.connect(self._create_timer_task)
        timer.auto_breaks_changed.connect(self._auto_breaks_changed)
        self.arrivals_screen.repeat_requested.connect(self._repeat_session)
        tasks = self.tasks_screen
        tasks.add_task_requested.connect(self._add_task)
        tasks.board_error.connect(self.notice.emit)
        tasks.completion_changed.connect(self._board_changed)
        timer.change_task.clicked.connect(self._reveal_task_selector)
        timer.continue_task.clicked.connect(self._continue_previous_task)
        tasks.focus_task_requested.connect(self._focus_board_task)
        tasks.start_task_requested.connect(self._start_board_task)
        self._build_focus_controls()
        tasks.delete_task_requested.connect(self._delete_task)
        tasks.pending_delete_started.connect(self._record_pending_task_delete)
        tasks.pending_delete_undone.connect(self._withdraw_pending_task_delete)
        tasks.rename_task_requested.connect(self._rename_task)
        self._connect_network_signals()

    def _connect_preferences(self) -> None:
        self.timer_screen.desktop_settings_button.clicked.connect(self.desktop_settings.open)
        self.desktop_settings.accepted.connect(self._render)
        self.presets = DurationPresets(
            self.timer_screen.preset_button, self.desktop_settings.prefs, self.strings, self.duration_spins
        )
        self.presets.apply_requested.connect(self._apply_duration_preset)
        self.presets.save_failed.connect(self.notice.emit)

    def _build_focus_controls(self) -> None:
        self._immersive = False
        self._nav_opacity = QGraphicsOpacityEffect(self.navigation)
        self._nav_opacity.setOpacity(1)
        self._nav_fade = QPropertyAnimation(self._nav_opacity, b"opacity", self)
        self._nav_fade.setDuration(280)
        self._duration_summary = ""
        self._settings_icon_need = None
        self.navigation.setGraphicsEffect(self._nav_opacity)
        self._mini = FloatingTimer(None, self.strings.text("window.title"))
        self._auto_floating = False
        self.desktop_settings = DesktopSettings(
            self, self.store.path.parent / "desktop.ini", self.strings,
            {"desktop.primary": self._primary_action, "timer.floating": self._toggle_floating_timer,
             "desktop.show": self._show_window},
        )
        self._connect_preferences()

        self._mini.primary.clicked.connect(lambda: self._primary_action())
        self._mini.finish.clicked.connect(
            lambda: self._issue(self.timer_screen._secondary_command)
        )
        action = QAction(self.strings.text("timer.floating"), self)
        action.setShortcut(QKeySequence("Ctrl+Shift+M"))
        action.triggered.connect(self._toggle_floating_timer)
        self.addAction(action)
        for widget in (self.clock, self.settings_button):
            widget.addAction(action)
            widget.setContextMenuPolicy(Qt.ContextMenuPolicy.ActionsContextMenu)
        self.clock.setToolTip(f"{action.text()}  {action.shortcut().toString(QKeySequence.NativeText)}")
        self.timer_screen.installEventFilter(self)
        self.clock.installEventFilter(self)
        self._header_band.installEventFilter(self)
        self.timer_screen.active_task_context.setTextFormat(Qt.TextFormat.PlainText)
        self.timer_screen.active_task_context.setAlignment(Qt.AlignmentFlag.AlignCenter)

    def _toggle_docked_timer(self) -> None:
        state = self._render_timer_state()
        if state.active and self.timer_dock.matches(state.display_timer):
            self._primary_action()

    def _minimized_changed(self) -> None:
        if self._closed:
            return
        if self.isMinimized():
            if self.desktop_settings.auto_show and not self._mini.isVisible():
                self._auto_floating = True
                self._mini.show()
                self._mini.adjustSize()
        elif self._auto_floating:
            self._mini.hide()
            self._auto_floating = False

    def _toggle_floating_timer(self) -> None:
        self._auto_floating = False
        self._mini.setVisible(not self._mini.isVisible())
        if self._mini.isVisible():
            self._mini.adjustSize()

    def eventFilter(self, watched, event):
        if (
            event.type() == QEvent.Type.MouseButtonPress
            and isinstance(event, QMouseEvent)
            and event.button() == Qt.MouseButton.LeftButton
            and self._device_role == "dial"
        ):
            self._show_clock_controls()
        elif (
            event.type() == QEvent.Type.MouseButtonPress
            and isinstance(event, QMouseEvent)
            and event.button() == Qt.MouseButton.LeftButton
            and self._immersive
        ):
            self._set_immersive(False)
        return super().eventFilter(watched, event)

    def _set_immersive(self, active: bool) -> None:
        self._immersive = active
        opacity = 0.8 if active else 1.0
        self._nav_fade.stop()
        if motion_enabled(self):
            self._nav_fade.setStartValue(self._nav_opacity.opacity())
            self._nav_fade.setEndValue(opacity)
            self._nav_fade.start()
        else:
            self._nav_opacity.setOpacity(opacity)
        self.timer_screen.task_selector_panel.setVisible(not active)
        reveal(self.timer_screen.controls_column)
        focus = self.tasks_screen.focus_active
        self.timer_screen.change_task.setVisible(focus and active)
        self.clock.immersive = active
        self.clock.update()
        if not active:
            self.timer_screen.active_task_context.hide()

    def _board_changed(self) -> None:
        self._render()
        self._sync()

    def _reveal_task_selector(self) -> None:
        self._set_immersive(False)
        self.timer_screen.task_combo.setFocus()

    def _continue_previous_task(self) -> None:
        task_id = self.timer_screen.continue_task.property("taskId")
        if task_id and not self.settings.get("selectedTaskId"):
            self._start_board_task(task_id)

    def _offer_previous_task(self, active: bool) -> None:
        button = self.timer_screen.continue_task
        if active or self.settings.get("selectedTaskId") or self._history_resolution_active:
            button.hide()
            return
        done = self.tasks_screen.completions.done
        pending = self.tasks_screen.pending_delete_task_id()
        open_tasks = {t["id"]: t["title"] for t in self.tasks
                      if t["id"].lower() not in done and t["id"] != pending}
        previous = max(
            (row for row in self.history
             if row.get("phase") == "focus" and row.get("taskId") in open_tasks),
            key=lambda row: parse_timestamp_ms(row.get("completedAt") or row.get("endedAt")) or 0,
            default=None,
        )
        if previous:
            task_id = previous["taskId"]
            button.setProperty("taskId", task_id)
            button.setText(self.strings.text("task.continue", title=open_tasks[task_id].replace("&", "&&")))
        button.setVisible(previous is not None)

    def _create_timer_task(self, title: str) -> None:
        self.tasks_screen.flush_pending_delete()
        dialog = self.timer_screen.task_dialog
        if self._add_task(title, from_timer=True):
            dialog.accept()
        else:
            dialog.show_failure()

    def _repeat_session(self, row: dict[str, Any]) -> None:
        if self._render_timer_state().active or self._history_resolution_active:
            self.notice.emit(self.strings.text("history.busy"))
            return
        task_id = row.get("taskId")
        if task_id and (task_id == self.tasks_screen.pending_delete_task_id()
                        or not any(task["id"] == task_id for task in self.tasks)):
            self.notice.emit(self.strings.text("history.unavailable"))
            return
        self._start_board_task(task_id)

    def _start_board_task(self, task_id: str | None) -> None:
        if self._render_timer_state().active or self._history_resolution_active:
            return
        self._focus_board_task(task_id)
        if self.settings.get("selectedTaskId") != task_id:
            return
        if self._selected_phase() != "focus":
            self._select_phase("focus")
        if self._selected_phase() == "focus" and self.settings.get("selectedTaskId") == task_id:
            self._primary_action()
            if self._render_timer_state().active:
                self._show_screen(0)

    def _focus_board_task(self, task_id: str | None) -> None:
        picker = self.timer_screen.task_combo
        index = picker.findData(task_id) if task_id else 0
        if index >= 0 and picker.isEnabled():
            self._task_selection_changed(index)

    def _connect_network_signals(self) -> None:
        screen = self.network_screen
        screen.replication_mode_requested.connect(self._replication_mode_changed)
        screen.privacy_policy_requested.connect(self._open_privacy_policy)
        screen.delete_account_requested.connect(self._delete_account_action)
        screen.create_room_requested.connect(self._create_iroh_room)
        screen.join_room_requested.connect(self._join_iroh_room)
        screen.copy_invite_requested.connect(self._copy_iroh_invite)
        screen.refresh_invite_requested.connect(self._refresh_iroh_invite)
        screen.sync_now_requested.connect(self._sync_iroh_now)
        screen.leave_room_requested.connect(self._leave_iroh_room)

    def _build_shortcuts(self) -> None:
        self.shortcuts = [
            QShortcut(QKeySequence(Qt.Key.Key_Space), self),
            QShortcut(QKeySequence("Ctrl+Shift+F"), self),
            *(QShortcut(QKeySequence(f"Ctrl+{index + 1}"), self) for index in range(4)),
        ]
        self.shortcuts[0].setAutoRepeat(False)
        QApplication.instance().focusChanged.connect(self._update_space_shortcut)
        self._update_space_shortcut()
        self.shortcuts[0].activated.connect(self._shortcut_primary_action)
        self.shortcuts[1].activated.connect(lambda: self._issue("finish"))
        for index, shortcut in enumerate(self.shortcuts[2:]):
            shortcut.activated.connect(
                lambda page=index: self._shortcut_show_screen(page)
            )

    def _update_space_shortcut(self) -> None:
        # Shortcut activation is too late to return Space to native controls.
        # Update arbitration before the next key event, including focus loss.
        self.shortcuts[0].setEnabled(not self._focused_widget_consumes_space())

    @staticmethod
    def _focused_widget_consumes_space() -> bool:
        # D71: the global Space shortcut must not steal Space from the
        # focused control. Buttons/checkboxes click with Space, text inputs
        # type it, combos/spins consume it for popup/editing.
        widget = QApplication.focusWidget()
        if widget is None:
            return False
        return isinstance(
            widget,
            (
                QAbstractButton,
                QLineEdit,
                QPlainTextEdit,
                QComboBox,
                QSpinBox,
            ),
        )

    @staticmethod
    def _focused_widget_is_text_input() -> bool:
        # D75: Ctrl+digit navigation must not fire while the user edits
        # text. QSpinBox/QComboBox own an embedded QLineEdit; when either
        # has focus the user is editing, so skip navigation.
        widget = QApplication.focusWidget()
        if widget is None:
            return False
        return isinstance(
            widget, (QLineEdit, QPlainTextEdit, QSpinBox, QComboBox)
        )

    def _shortcut_primary_action(self) -> None:
        if self._focused_widget_consumes_space():
            return
        self._primary_action()

    def _shortcut_show_screen(self, index: int) -> None:
        if self._focused_widget_is_text_input():
            return
        self.navigation.screen_requested.emit(index)

    def _settings_toggled(self, visible: bool) -> None:
        self._restore_settings = False
        if visible and getattr(self, "_immersive", False):
            self._set_immersive(False)
        self.timer_screen.set_settings_visible(visible)
        # D76: settings panel needs room beside the timer column; derive
        # the window minimum from layout size hints, capped to the
        # available screen width so small displays never clip. Scroll
        # (settings_scroll) covers short heights.
        if hasattr(self, "setMinimumWidth"):
            try:
                width_before = self.width()
                self.setMinimumWidth(self._settings_minimum_width(visible))
                self.updateGeometry()
                self._follow_settings_width(visible, width_before)
            except RuntimeError:
                pass
        label = self.strings.text(
            "status.settings_hide" if visible else "status.settings_show"
        )
        self.settings_button.setToolTip(label)
        self.settings_button.setAccessibleName(label)

    def _follow_settings_width(self, visible: bool, width_before: int) -> None:
        """DSK-12: closing Settings gives back the width opening it took.

        Opening Settings may widen the window to the new minimum. Closing
        it restores the earlier width, unless the user resized the window
        while Settings was open or the window is maximized or full screen.
        """
        if visible:
            # The new minimum, not width(): a platform window may report
            # the resize later than setMinimumWidth returns.
            widened = max(width_before, self.minimumWidth())
            self._settings_width_restore = (
                (width_before, widened) if widened > width_before else None
            )
            return
        restore = getattr(self, "_settings_width_restore", None)
        self._settings_width_restore = None
        if restore is None or self.isMaximized() or self.isFullScreen():
            return
        earlier, widened = restore
        if self.width() == widened:
            self.resize(earlier, self.height())

    def _settings_minimum_width(self, visible: bool) -> int:
        base = 600
        if not visible:
            return base
        hint = self._settings_content_width_hint()
        available = self._available_screen_width()
        if available > 0:
            return min(max(base, hint), available)
        return max(base, hint)

    def _settings_content_width_hint(self) -> int:
        try:
            hint = self.timer_screen.sizeHint().width()
        except RuntimeError:
            return 600
        margins = self.outer_layout.contentsMargins()
        chrome = margins.left() + margins.right() + 48
        return hint + chrome

    def _available_screen_width(self) -> int:
        return self._available_screen_size().width()

    @staticmethod
    def _available_screen_size() -> QSize:
        try:
            screen = QApplication.primaryScreen()
            if screen is None:
                return QSize(0, 0)
            return screen.availableGeometry().size()
        except RuntimeError:
            return QSize(0, 0)

    def _display_screen(self, index: int) -> None:
        self.page_stack.show_page(index)
        if index and self._immersive:
            self._set_immersive(False)
        self.navigation.select(index)
        self.settings_button.setVisible(index == 0)
        # The settings action takes header width from the navigation.
        self._schedule_nav_reflow()
        self._render()
        focus_targets = (
            self.primary_button,
            self.task_input,
            self.history_list,
            # D72: network screen needs a keyboard target like the other
            # three pages; the replication-mode combo is always focusable.
            self.replication_mode_combo,
        )
        if index < len(focus_targets):
            focus_targets[index].setFocus(Qt.FocusReason.ShortcutFocusReason)

    def _apply_responsive_layout(self) -> None:
        # DESIGN 6: the remote has no dial beside its controls.
        landscape = self.width() > self.height() and self._device_role != "remote"
        compact = self.width() < 780 or self.height() < 540
        if landscape == self._landscape and compact == self._compact:
            return
        self._landscape = landscape
        self._compact = compact
        self.outer_layout.setContentsMargins(
            12 if compact else 24,
            10 if compact else 18,
            12 if compact else 24,
            12 if compact else 22,
        )
        self.outer_layout.setSpacing(8 if compact else 15)
        # Compact windows keep the header band flush so the page below
        # keeps the same height it had before the band existed.
        self._header_layout.setContentsMargins(
            12 if compact else 14,
            0 if compact else 10,
            12 if compact else 14,
            0 if compact else 10,
        )
        self.timer_screen.apply_responsive_layout(
            landscape=landscape,
            compact=compact,
        )

    def _fit_default_width_to_navigation(self) -> None:
        # DSK-01: platform fonts differ (macOS 13 pt, Fusion 9 pt), so no
        # single default width fits the navigation everywhere. Open wide
        # enough for the measured one-row navigation when the screen
        # allows it. Polish first: the root style sheet sets the font the
        # header inherits, and an unshown window has not applied it yet.
        self.centralWidget().ensurePolished()
        need_row, _need_menu = self.navigation.measured_nav_needs()
        width = need_row + self._header_chrome_width()
        available = self._available_screen_width()
        if available > 0:
            width = min(width, available)
        if width > self.width():
            self.resize(width, self.height())

    def _schedule_nav_reflow(self) -> None:
        # R52-D05: resize/change events run inside Qt event propagation,
        # where synchronous layout mutation aborts on some Qt releases.
        # Coalesce through the event loop like the settings reflow timer.
        timer = getattr(self, "_nav_reflow_timer", None)
        if timer is None:
            timer = QTimer(self)
            timer.setSingleShot(True)
            timer.timeout.connect(self._reflow_navigation)
            self._nav_reflow_timer = timer
        if not timer.isActive():
            timer.start()

    def _reflow_navigation(self) -> None:
        # UX round 2 B1: the destinations either fit one row or collapse
        # into the menu button. They never stack, so the header keeps its
        # one-row height and the window minimum never grows for it. Only a
        # wrapped account label (R55-D09) can add to the header's height,
        # and the page gives way for it (see _keep_header_whole).
        navigation = getattr(self, "navigation", None)
        if navigation is None:
            return
        need_row, need_menu = navigation.measured_nav_needs()
        self._fit_duration_summary(need_row)
        avail = self._header_nav_avail()
        if avail <= 0:
            return
        if self._fit_account_label_for_row(need_row - avail):
            navigation.set_nav_mode("row")
            width = need_row
        else:
            navigation.set_nav_mode("menu")
            width = min(need_menu, avail)
            navigation.fit_menu_label(width)
        self._sync_nav_extent(navigation, width)

    def _fit_duration_summary(self, need_row: int) -> None:
        button = self.settings_button
        if button.isHidden():
            return
        # The optional summary spends only space left after the one-line account
        # label and the navigation row fit. Their budget must stay independent of it.
        if self._settings_icon_need is None:
            self._settings_icon_need = self._action_need(button)
        room = self._header_nav_avail() + self._settings_icon_need - need_row
        summary = self._duration_summary
        metrics = button.fontMetrics()
        if not summary or room < self._settings_icon_need + metrics.horizontalAdvance(summary):
            summary = ""
        self._show_duration_summary(summary)
        if summary and self._action_need(button) > room:
            self._show_duration_summary("")

    def _show_duration_summary(self, summary: str) -> None:
        button = self.settings_button
        if button.icon().isNull():
            button.setText(f"{summary}  ⚙" if summary else "⚙")
        else:
            button.setText(summary)
            style = Qt.ToolButtonStyle
            button.setToolButtonStyle(style.ToolButtonTextBesideIcon if summary else style.ToolButtonIconOnly)
        if not summary:
            self._settings_icon_need = None

    def _fit_account_label_for_row(self, shortfall: int) -> bool:
        """Whether the one-row navigation fits, wrapping the account label if needed.

        R55-D09: wide fonts (DejaVu, Liberation) left the row a few pixels
        short at large sizes, so the destinations collapsed into the menu
        beside a one-line account label. The account label wraps between
        words (DSK-14) before the destinations give up their row, but only
        when the wrapped label is narrow enough to free the missing width.
        """
        account = getattr(self, "account_button", None)
        if account is None:
            return shortfall <= 0
        budget = self._account_wrap_budget(account, shortfall)
        account.set_width_budget(budget)
        return shortfall <= 0 or budget is not None

    def _account_wrap_budget(self, account: WrappingPushButton, shortfall: int) -> int | None:
        """Account width that frees the shortfall, or None to keep one line."""
        if shortfall <= 0:
            return None
        # A hidden account needs no width, so it has nothing to give.
        budget = self._action_need(account) - shortfall
        if budget <= 0:
            return None
        # The wrapped label may still be wider than the budget: one long
        # word, or the style sheet minimum width.
        if account.hint_for_label(account.text(), budget).width() > budget:
            return None
        return budget

    def _sync_nav_extent(self, navigation: ScreenNavigation, width: int) -> None:
        # DSK-01: QScrollArea caches the first size hint of its widget, so
        # the measured width is pinned here; a later font change would
        # otherwise leave a stale, clipping width. The pinned height keeps
        # the one-row navigation whole when the header actions are shorter.
        scroll = getattr(self, "_nav_scroll", None)
        if scroll is None:
            return
        scroll.setMinimumWidth(width)
        scroll.setMinimumHeight(navigation.minimumSizeHint().height())
        self._keep_header_whole(self.minimumHeight())

    def _keep_header_whole(self, minimum_height: int) -> None:
        # A layout short of room shrinks its tallest item first. That cuts
        # the header and lets the page cover it. The page minimum is what
        # the window minimum leaves below the header, so the page gives
        # way instead and the header stays whole.
        margins = self.outer_layout.contentsMargins()
        chrome = margins.top() + margins.bottom() + self.outer_layout.spacing()
        # Activate first: the nested header row still caches the height
        # it had before the navigation minimum changed.
        self._band_layout.activate()
        if not self.timer_dock.isHidden():
            chrome += self.timer_dock.minimumSizeHint().height() + self.outer_layout.spacing()
        header = self._header_band.minimumSizeHint().height()
        self.page_stack.setMinimumHeight(max(0, minimum_height - chrome - header))

    def _header_nav_avail(self) -> int:
        central = self.centralWidget()
        if central is None or central.width() <= 0:
            return 0
        return central.width() - self._header_chrome_width()

    def _header_chrome_width(self) -> int:
        """Header width spent on everything except the navigation."""
        margins = self.outer_layout.contentsMargins()
        band = self._header_layout.contentsMargins()
        chrome = margins.left() + margins.right() + band.left() + band.right()
        # Header holds nav scroll, stretch, settings, account: 3 gaps.
        chrome += 3 * self._header_gap()
        settings = getattr(self, "settings_button", None)
        if settings is not None and not settings.isHidden():
            chrome += self._settings_icon_need or self._action_need(settings)
        chrome += self._action_need(getattr(self, "account_button", None))
        return chrome

    @staticmethod
    def _action_need(action: QWidget | None) -> int:
        if action is None or action.isHidden():
            return 0
        try:
            # The width the layout grants when nothing squeezes the action:
            # its hint, raised to any explicit minimum. The laid-out width
            # is not used: right after a font change it is still the old
            # one, and the navigation would stay stacked without need.
            hint = action.sizeHint()
            if isinstance(action, WrappingPushButton):
                # R55-D09: the header budget starts from the one-line label;
                # a wrapped label is a choice the navigation reflow made.
                hint = action.one_line_size_hint()
            return max(
                hint.expandedTo(action.minimumSize()).width(),
                action.minimumSizeHint().width(),
            )
        except RuntimeError:
            return 0

    def _header_gap(self) -> int:
        raw = self._header_layout.spacing()
        if raw >= 0:
            return raw
        try:
            metric = QStyle.PixelMetric.PM_LayoutHorizontalSpacing
            return max(0, self.style().pixelMetric(metric))
        except RuntimeError:
            return 0

    def _render_data_key(self) -> tuple[Any, ...]:
        return (
            getattr(self, "_state_generation", 0),
            id(self.history),
            len(self.history),
            id(self.tasks),
            len(self.tasks),
            id(self.known_tasks),
            len(self.known_tasks),
            self.settings.get("selectedTaskId"),
            self._history_resolution_active,
            self._sync_route_active(),
            date.today(),
        )

    def _render_focus_controls(self, state: TimerRenderState) -> None:
        self.tasks_screen.can_start = not state.active
        summary = "" if state.active else " · ".join(str(spin.value()) for spin in self.duration_spins.values())
        if summary != self._duration_summary:
            self._duration_summary = summary
            reveal(self.settings_button)
            reveal(self.timer_screen.right_panel)
            self._schedule_nav_reflow()
        title = ""
        if state.active and state.display_timer.get("phase") == "focus":
            task_id = state.display_timer.get("taskId")
            title = next(
                (task["title"] for task in self.tasks if task["id"] == task_id),
                self.known_tasks.get(task_id, {}).get("title", "") if task_id else "",
            )
        self.timer_screen.clock_task.setText(title)
        label = self.timer_screen.active_task_context
        # DESIGN 6: the clock shows the name under its dial instead.
        if self._immersive and title and self._device_role != "dial":
            label.setText(label.fontMetrics().elidedText(
                title, Qt.TextElideMode.ElideRight, self.clock.width()
            ))
            label.setToolTip(title)
            label.show()
        else:
            label.hide()
        self._mini.render(self.clock.time_text, title, self.primary_button, self.finish_button)
        show_dock = state.active and self.page_stack.currentIndex() != 0
        if self.timer_dock.isHidden() == show_dock:
            self.timer_dock.setVisible(show_dock)
            reveal(self.timer_dock)
            self._schedule_nav_reflow()
        if show_dock:
            context = title or self.strings.text(f"phase.{state.display_timer['phase']}")
            self.timer_dock.update_timer(state.display_timer, self.clock.time_text, context, self.primary_button)

    def _render_personalization(self, state: TimerRenderState) -> None:
        self.ambience.set_running(
            self.desktop_settings.rain
            and state.status == "running"
            and (state.remaining > 0 or state.in_flow)
            and state.display_timer.get("phase") == "focus"
            and not self._sound_active
        )

    def _sync_timer_settings(self, state: TimerRenderState) -> None:
        running = state.status == "running"
        if running == self._timer_running:
            return
        self._timer_running = running
        self._set_immersive(
            running
            and self.page_stack.currentIndex() == 0
            and not self._focused_widget_is_text_input()
        )
        # A remote start must never interrupt an edit. Manual toggles win until the next run.
        if running and self.settings_button.isChecked() and not self._focused_widget_is_text_input():
            self.settings_button.setChecked(False)
            self._restore_settings = True
        elif not running and self._restore_settings and self._device_role == DEFAULT_ROLE:
            self.settings_button.setChecked(True)

    def _render(self) -> None:
        state = self._render_timer_state()
        self._sync_timer_settings(state)
        self._render_personalization(state)
        data_key = self._render_data_key()
        tick_fast = (
            getattr(self, "_tick_only_render", False)
            and data_key == getattr(self, "_last_full_render_key", None)
        )
        if tick_fast:
            focus_count = getattr(self, "_cached_focus_count", None)
        else:
            focus_count = completed_focus_count_for_day(self.history)
            self._cached_focus_count = focus_count
        self.timer_screen.render_clock(state, self.history, focus_count=focus_count)
        self._render_network()
        if not tick_fast:
            self._render_task_selector(state.display_timer, state.active)
        self._update_tray_progress(state.display_progress, state.active)
        self.timer_screen.render_controls(
            state,
            selected_phase=self._selected_phase(),
            mutations_enabled=not self._history_resolution_active,
            sound_active=self._sound_active,
            skip_destination=self._skip_destination(state),
        )
        self._render_focus_controls(state)
        self._render_transition(state, tick_fast)
        labels = self.timer_screen.status_labels()
        self._render_tray(
            state.status, state.remaining, labels,
            time_text=state.display_time_text, in_flow=state.in_flow,
        )
        if not tick_fast:
            self._render_secondary_views(state, data_key)
        self._render_break_moment(state)
        self._render_flow_reached_alert(state)
        self._render_completion_notification(state.source_timer, state.status)
        self._follow_break_sky(state.source_timer)
        self._render_device_role(state)

    def _render_secondary_views(self, state: TimerRenderState, data_key: Any) -> None:
        self._render_history()
        self._offer_previous_task(state.active)
        self.tasks_screen.render(
            self.tasks,
            self.history,
            selected_task_id=self.timer_screen.task_combo.currentData(),
            mutations_enabled=not self._history_resolution_active,
        )
        self._last_full_render_key = data_key
        if hasattr(self, "typed_start_field") and self.typed_start_field.text():
            self.typed_start_field.refresh_preview()

    def _render_transition(self, state: TimerRenderState, tick_fast: bool) -> None:
        key = (state.source_timer.get("id"), state.status)
        if not tick_fast or getattr(self, "_transition_key", None) != key:
            self._transition_key = key
            self._credited_focus = credited_focus(state.source_timer, self.history)
            self._credit_summary = self._credit_for_task(state)
        self.timer_screen.render_end_hint(state, self._upcoming_break(state), self._credit_summary)

    def _credit_for_task(self, state: TimerRenderState) -> str:
        if self._credited_focus is None:
            self.timer_screen.end_hint.setToolTip("")
            return ""
        task_id = self._credited_focus.get("taskId")
        title = next(
            (task["title"] for task in self.tasks if task["id"] == task_id),
            self.known_tasks.get(task_id, {}).get("title", ""),
        )
        label = self.timer_screen.end_hint
        label.setToolTip(f"<qt>{html.escape(title)}</qt>" if title else "")
        room = label.width() if label.isVisible() else self.clock.width()
        short = label.fontMetrics().elidedText(title, Qt.TextElideMode.ElideRight, room)
        action = self.primary_button.text() if state.status == "completed" else None
        return credit_text(
            self.strings, self._credited_focus, short, self.tasks_screen.estimate_for(task_id) if task_id else 0,
            self.history, action,
        )

    def _render_timer_state(self) -> TimerRenderState:
        source_timer = self._current_timer()
        now_ms = self._guarded_timer_now_ms(source_timer)
        selected_phase = self._selected_phase()
        preview_phase = self._preview_completed_phase(source_timer, now_ms)
        display_phase = preview_phase or selected_phase
        break_duration_ms = self._preview_break_duration_ms(
            source_timer.get("status", "idle"), display_phase
        )
        return self.timer_screen.presentation(
            source_timer,
            selected_phase=selected_phase,
            settings=self.settings,
            now_ms=now_ms,
            preview_phase=preview_phase,
            break_duration_ms=break_duration_ms,
        )

    def _preview_break_duration_ms(
        self, status: str, display_phase: str
    ) -> int | None:
        if status not in {"idle", "completed"} or display_phase not in {
            "short_break",
            "long_break",
        }:
            return None
        durations_ms = self.settings.get("durationsMs")
        if not isinstance(durations_ms, dict):
            return None
        try:
            return self.store.break_length_ms(
                display_phase, durations_ms, self.history
            )
        except (OSError, sqlite3.Error, SharedCoreError, ValueError):
            return None

    def _guarded_timer_now_ms(self, source_timer: dict[str, Any]) -> int:
        try:
            now_ms = self.store.effective_timer_now_ms(source_timer)
        except (OSError, sqlite3.Error, SharedCoreError) as error:
            # D48-07: shared tick/render clock budget; keep last-known.
            if should_capture_clock_failure(error):
                capture_exception(error)
            return self._fallback_timer_now_ms()
        except ValueError:
            return self._fallback_timer_now_ms()
        note_clock_recovery()
        self._last_timer_now_ms = now_ms
        return now_ms

    def _fallback_timer_now_ms(self) -> int:
        cached = getattr(self, "_last_timer_now_ms", None)
        if isinstance(cached, int):
            return cached
        try:
            return max(1, int(time.time() * 1000))
        except (OSError, ValueError, TypeError, OverflowError):
            return 1

    def _skip_destination(self, state: TimerRenderState) -> str | None:
        """Core-decided phase the idle skip button jumps to, or None."""
        if state.active:
            return None
        return self._core_destination(self._selected_phase(), self._fallback_timer_now_ms())

    def _upcoming_break(self, state: TimerRenderState) -> str | None:
        if state.status != "running" or state.display_timer.get("phase") != "focus":
            return None
        if self._selected_phase() != "focus" or state.now_ms is None:
            return None
        return self._core_destination("focus", state.now_ms)

    def _core_destination(self, phase: str, now_ms: int) -> str | None:
        # One Core dispatch per minute, state revision, and local timezone, not per tick.
        memo_key = (
            phase,
            now_ms // 60_000,
            getattr(self, "_state_generation", 0),
            id(self.history),
            len(self.history),
            _local_tz_signature(),
        )
        memo = getattr(self, "_skip_destination_memo", None)
        if memo is not None and memo[0] == memo_key:
            return memo[1]
        try:
            destination = self.store.skip_destination(phase, self.history, now_ms)
        except (ValueError, SharedCoreError) as error:
            capture_exception(error)
            destination = None
        self._skip_destination_memo = (memo_key, destination)
        return destination

    def _skip_phase(self) -> None:
        self._skip_destination_memo = None
        destination = self._skip_destination(self._render_timer_state())
        if destination is None:
            return
        self._select_phase(destination)

    def _preview_completed_phase(
        self, source_timer: dict[str, Any], now_ms: int
    ) -> str | None:
        if source_timer.get("status") != "completed":
            return None
        if (source_timer.get("lastIntent") or {}).get("type") == "finish":
            return None
        if self._selected_phase() != source_timer.get("phase"):
            return None
        return self.store.preview_selected_phase(
            source_timer,
            self.history,
            bool(self.settings.get("autoStartBreaks")),
            now_ms,
        )

    def _render_task_selector(
        self,
        timer: dict[str, Any],
        active: bool,
    ) -> None:
        self.tasks_screen.focus_active = active and timer.get("phase") == "focus"
        self.timer_screen.render_task_selector(
            timer,
            active,
            selected_phase=self._selected_phase(),
            settings=self.settings,
            tasks=self.tasks,
            known_tasks=self.known_tasks,
            mutations_enabled=not self._history_resolution_active,
        )

    def _render_history(self) -> None:
        self.arrivals_screen.render(
            self.history,
            self.known_tasks,
            sync_route_active=self._sync_route_active(),
        )

    def _sync_route_active(self) -> bool:
        """Whether changes have somewhere to sync to right now.

        The Iroh route is saved only once a usable room exists; the Cloud
        route syncs only while signed in.
        """
        return sync_route_active(
            self.replication_mode, signed_in=bool(self.cloud.authenticated)
        )

    def _render_network(self) -> None:
        if not hasattr(self, "network_screen"):
            return
        room = self._cached_iroh_room_value()
        if hasattr(self, "tasks_screen"):
            account = self.user.get("id") if isinstance(getattr(self, "user", None), dict) else None
            room_id = (room or {}).get("roomId", "") if self.replication_mode == "iroh" else None
            self.tasks_screen.use_workspace(room_id, account)
        available = self.iroh is not None and self.iroh.availability()[0]
        reason = self._iroh_unavailable_reason(available)
        self.network_screen.render(
            replication_mode=self.replication_mode,
            iroh_status=self._iroh_status,
            iroh_details=self._iroh_details,
            invite=self._iroh_invite,
            room=room,
            available=available,
            unavailable_reason=reason,
            cloud_authenticated=self.cloud.authenticated,
            cloud_deleting_account=self.cloud.deleting_account,
        )
        self._render_account_button_mode()
        self._render_save_status()

    def _render_save_status(self) -> None:
        if not hasattr(self, "tasks_screen"):
            return
        journal = self.tasks_screen.completions
        message = self.strings.text("sync.local")
        if journal.blocked:
            message = self.strings.text("task.save_failed")
        elif self.replication_mode == "centralized" and self.cloud.authenticated:
            waiting = getattr(self, "_waiting", 0)
            locally_saved = False
            if journal.pending:
                task_ids = {task["id"].lower() for task in self.tasks}
                count = len(journal.pending & task_ids)
                if journal.local_only:
                    locally_saved = count > 0
                else:
                    waiting += count
            synced = bool(getattr(self, "_account_synced", False))
            detail = self._sync_detail(waiting, synced)
            if detail is not None:
                message = detail
            elif synced:
                message = self.strings.text("sync.saved")
            if locally_saved:
                message += " · " + self.strings.text("sync.completion_local")
            if getattr(self, "_completion_error", ""):
                message += " · " + self._completion_error
        self.network_screen.set_save_status(message)
        self._render_sync_attention()

    def _render_account_button_mode(self) -> None:
        enabled = self.replication_mode == "centralized"
        if self.account_button.isEnabled() != enabled:
            self.account_button.setEnabled(enabled)
        if enabled:
            presentation = build_account_presentation(
                self.strings,
                authenticated=bool(self.cloud.authenticated),
                account_switch_pending=(
                    getattr(self, "_account_switch_user", None) is not None
                ),
                history_resolution_active=bool(
                    getattr(self, "_history_resolution_active", False)
                ),
            )
            tooltip = presentation.tooltip
            accessible = presentation.accessible_name
        else:
            tooltip = self.strings.text("network.account_inactive")
            accessible = self.strings.text("network.account_inactive_accessible")
        if self.account_button.toolTip() != tooltip:
            self.account_button.setToolTip(tooltip)
        if self.account_button.accessibleName() != accessible:
            self.account_button.setAccessibleName(accessible)
            reveal(self.account_button)

    def _cached_iroh_room_value(self) -> Any:
        try:
            room = self.store.iroh_room()
        except SecureStoreError as error:
            # R49-D08: infra-backed secure-store failures share the
            # room-read budget; malformed-data stays silent like validation.
            if should_capture_secure_store_error(error):
                if should_capture_room_read_failure(error):
                    capture_exception(error)
            return getattr(self, "_cached_iroh_room", None)
        except (OSError, sqlite3.Error) as error:
            # R49-D08: per-render room-read budget; reuse cached room.
            if should_capture_room_read_failure(error):
                capture_exception(error)
            return getattr(self, "_cached_iroh_room", None)
        except (ValueError, KeyError):
            # validation stays silent; reuse cached room.
            return getattr(self, "_cached_iroh_room", None)
        note_room_read_recovery()
        self._cached_iroh_room = room
        return room

    def _iroh_unavailable_reason(self, available: bool) -> str:
        if self.iroh is not None and not available:
            return self.iroh.availability()[1]
        if self.iroh is None:
            return self.strings.text("network.iroh_not_packaged")
        return ""

    def _render_tray(
        self,
        status: str,
        remaining: int,
        status_labels: dict[str, str],
        *,
        time_text: str | None = None,
        in_flow: bool = False,
    ) -> None:
        if not self.tray:
            return
        remaining_text = time_text if time_text is not None else format_remaining(remaining)
        status_label = self.strings.text("phase.flow") if in_flow else status_labels.get(status, status)
        selected_phase = self._selected_phase()
        primary_enabled = self.primary_button.isEnabled()
        signature = (remaining_text, status_label, status, in_flow, selected_phase, primary_enabled)
        if signature == getattr(self, "_tray_render_signature", None):
            return
        self._tray_render_signature = signature
        self.tray.setToolTip(
            self.strings.text("tray.tooltip", remaining=remaining_text, status=status_label)
        )
        self.tray_primary.setText(self._tray_primary_label(status, selected_phase, in_flow))
        self.tray_primary.setEnabled(primary_enabled)

    def _tray_primary_label(self, status: str, selected_phase: str, in_flow: bool) -> str:
        if in_flow and status in ("running", "paused"):
            return self.strings.text("status.finish")
        if status == "running":
            return self.strings.text("tray.primary.pause")
        if status == "paused":
            return self.strings.text("tray.primary.resume")
        return self.strings.text(
            "tray.primary.start",
            phase=self.strings.text(f"phase.{selected_phase}").lower(),
        )

    def _render_flow_reached_alert(self, state: TimerRenderState) -> None:
        timer_id = state.source_timer.get("id")
        if not state.in_flow or state.status != "running" or not timer_id:
            return
        if timer_id == getattr(self, "_flow_alerted_timer_id", None):
            return
        self._flow_alerted_timer_id = timer_id
        self.completion_sound.play()
        if self.tray and not self._is_window_foreground():
            self.tray.showMessage(
                self.strings.text("flow.reached_title"),
                self.strings.text("flow.reached_message"),
                self.app_icon,
                5000,
            )

    def _render_completion_notification(
        self,
        source_timer: dict[str, Any],
        status: str,
    ) -> None:
        timer_id = source_timer.get("id")
        if (
            status != "completed"
            or timer_id in self.provisional_auto_break_timer_ids
            or timer_id == self._notified_timer_id
        ):
            return
        self._notified_timer_id = timer_id
        self._notify(
            self.strings.text("status.service_arrived"),
            self.strings.text(
                "status.service_completed",
                phase=self.strings.text(f"phase.{source_timer['phase']}"),
            ),
        )

    def _refresh_stylesheet(self) -> None:
        palette_key = (QApplication.palette().cacheKey(), self._night_key())
        font_scale = _app_font_scale()
        if palette_key == self._palette_key and font_scale == getattr(
            self, "_font_scale", None
        ):
            return
        self._palette_key = palette_key
        self._font_scale = font_scale
        palette = self._window_palette()
        sheet = "\n".join(  # noqa: FLY002 - screen styles compose independently
            (
                self._stylesheet(palette),
                TimerScreen.stylesheet(palette),
                TasksScreen.stylesheet(palette),
                ArrivalsScreen.stylesheet(palette),
                NetworkScreen.stylesheet(palette),
            )
        )
        # Dialogs, menus and message boxes of the window inherit its sheet but
        # keep the day palette, so the night sheet stays on the central widget.
        self.setStyleSheet(sheet)
        night = self._night_stylesheet(sheet)
        self.centralWidget().setStyleSheet("" if night == sheet else night)

    @staticmethod
    def _stylesheet(palette: QPalette | None = None) -> str:
        palette = palette or QApplication.palette()
        scale = _app_font_scale()
        sheet = """
        QWidget#root { background: palette(window); color: palette(window-text); font-family: @brand; font-size: 12px; }
        QLabel#brand { color: palette(window-text); font-family: @brand; font-size: 24px; font-weight: 900; letter-spacing: 2px; }
        QLabel#tagline, QLabel#device { color: palette(window-text); font-family: @brand; font-size: 9px; letter-spacing: 2px; }
        QFrame#ticket { background: palette(base); color: palette(text); border: 1px solid @steel; border-radius: 16px; }
        QLabel#sectionTitle { color: palette(text); font-family: @brand; font-size: 14px; font-weight: 900; letter-spacing: 1px; }
        QPushButton { min-height: 29px; background: palette(button); color: palette(text); border: 2px solid @border; border-radius: 11px; padding: 3px 7px; font-weight: 700; }
        QPushButton:hover { border-color: @steel; }
        QPushButton:pressed { border-color: @signal; }
        QPushButton:focus { border: 3px solid @signal; }
        QPushButton:disabled { color: palette(window-text); border-color: palette(dark); background: palette(midlight); }
        QPushButton#primaryButton:disabled { color: palette(window-text); border-color: palette(dark); background: palette(midlight); }
        QPushButton#dangerButton:disabled { color: palette(window-text); border-color: palette(dark); background: palette(midlight); }
        QPushButton#primaryButton { min-height: 36px; font-size: 14px; }
        QPushButton#accountButton { min-width: 72px; max-width: 150px; }
        QPushButton#accountButton[compact="true"] { min-width: 36px; max-width: 36px; min-height: 36px; max-height: 36px; padding: 0; }
        QPushButton[screen="true"] { min-width: 64px; font-family: @brand; }
        QToolButton#settingsButton { font-size: 24px; }
        QLabel#microLabel { color: palette(text); font-family: @brand; font-size: 9px; letter-spacing: 1px; }
        QLabel#currentTask { color: palette(window-text); font-weight: 700; }
        QLabel#clockTask { color: palette(window-text); font-family: @brand; font-size: 24px; font-weight: 700; }
        QLabel#breakSuggestion { color: palette(window-text); font-family: @brand; font-size: 24px; font-weight: 700; }
        QLabel#backToItTitle { color: palette(text); font-family: @brand; font-size: 14px; font-weight: 900; }
        *[deviceRole="remote"] QPushButton, *[deviceRole="remote"] QComboBox, *[deviceRole="remote"] QPushButton#primaryButton { font-size: 20px; min-height: 48px; }
        QLabel#taskSubtitle { color: palette(text); font-family: @brand; font-size: 9px; letter-spacing: 1px; }
        QComboBox, QLineEdit, QPlainTextEdit { min-height: 29px; background: palette(base); color: palette(text); border: 2px solid @border; border-radius: 8px; padding: 2px 6px; placeholder-text-color: @placeholder; }
        QComboBox:focus, QLineEdit:focus, QPlainTextEdit:focus, QSpinBox:focus { border: 3px solid @signal; }
        QCheckBox::indicator { border: 2px solid palette(text); background: palette(base); }
        QCheckBox::indicator:checked { background: @signal; background-clip: content; padding: 2px; }
        QCheckBox::indicator:disabled { border-color: palette(dark); }
        QCheckBox::indicator:checked:disabled { background: palette(dark); }
        QStatusBar { background: palette(window); color: palette(window-text); }
        """ + _railway_stylesheet(palette)
        sheet = (
            sheet.replace("@brand", BRAND_CSS)
            .replace("font-size: 12px", f"font-size: {9.0 * scale:.1f}pt").replace("font-size: 24px", f"font-size: {18.0 * scale:.1f}pt")
            .replace("font-size: 14px", f"font-size: {10.5 * scale:.1f}pt").replace("font-size: 9px", f"font-size: {6.75 * scale:.1f}pt")
            .replace("@steel", STEEL).replace("@signal", signal_accent(palette)).replace("@danger", danger_text(palette))
            .replace("@border", control_border(palette)).replace("@placeholder", placeholder_text(palette))
        )
        # R52-D04: scale each pixel dimension once. Chained str.replace
        # calls re-scaled values just created (36px->72px, then 72px->144px).
        return re.sub(
            r"\b(29|36|64|72|150)px\b",
            lambda match: f"{round(int(match.group(1)) * scale)}px",
            sheet,
        )

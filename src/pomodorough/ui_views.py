"""Main window layout, styling, navigation, and render orchestration."""

from __future__ import annotations

import re
import sqlite3
import time
from datetime import date
from typing import Any

from PySide6.QtCore import QEvent, QSize, Qt, QTimer
from PySide6.QtGui import QAction, QKeySequence, QMouseEvent, QPalette, QShortcut
from PySide6.QtWidgets import (
    QAbstractButton,
    QApplication,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QLabel,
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

from .account_resolution_controller import build_account_presentation
from .break_moment import in_break
from .break_night_window import BreakNightWindowMixin
from .break_return_window import BreakReturnWindowMixin
from .core import _local_tz_signature, completed_focus_count_for_day, format_remaining
from .desktop_settings import DesktopSettings
from .device_role_window import DeviceRoleWindowMixin
from .dial_spec import (
    BRAND_TICKET,
    BRAND_TRACK,
    FOCUS,
    LONG_BREAK,
    SHORT_BREAK,
)
from .duration_presets import DurationPresets
from .floating_timer import FloatingTimer
from .font_families import BRAND_CSS
from .mountains_screen import MountainsScreen
from .network_screen import PRIVACY_POLICY_URL as PRIVACY_POLICY_URL, NetworkScreen
from .railway_palette import (
    DANGER,
    MUTED,
    PLATFORM,
    PLATFORM_DEEP,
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
from .screen_navigation import ScreenNavigation as ScreenNavigation, resolve_route
from .secure_store import SecureStoreError, should_capture_secure_store_error
from .sentry_monitoring import (
    capture_exception,
    note_clock_recovery,
    note_room_read_recovery,
    should_capture_clock_failure,
    should_capture_room_read_failure,
)
from .settings_button import SettingsButton
from .settings_screen import SettingsScreen
from .shared_core import SharedCoreError
from .sync_attention_window import SyncAttentionWindowMixin
from .sync_route import sync_route_active
from .timer_dock import TimerDock
from .timer_state import TimerRenderState, build_timer_render_state
from .today_screen import TodayScreen
from .today_window import TodayWindowMixin
from .typed_start_window import TypedStartWindowMixin
from .ui_motion import PageFade, reveal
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
    """Page area that gives way to the header in a short window."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.fade = PageFade(self)

    def show_page(self, index: int) -> None:
        if index != self.currentIndex():
            self.setCurrentIndex(index)
            self.fade.start()

    def hasHeightForWidth(self) -> bool:
        return False


def _header_stylesheet(palette: QPalette) -> str:
    band, ink = band_colors(palette)
    muted = STEEL if band == PLATFORM else MUTED
    ring = TICKET if band == PLATFORM else "@signal"
    return (
        f"QWidget#headerBand, QFrame#timerDock {{ background: {band}; border-radius: 15px; }}\n"
        f"QFrame#syncAttention {{ background: {TICKET}; border-radius: 15px; }}\n"
        f"QFrame#syncAttention QLabel {{ color: {TRACK}; }}\n"
        "QScrollArea#navScroll, QScrollArea#navScroll > QWidget > QWidget { background: transparent; }\n"
        f'QPushButton[screen="true"] {{ background: {band}; color: {ink}; border: 2px solid {band}; border-left: 4px solid {band}; }}\n'
        f'QPushButton[screen="true"]:hover {{ border-color: {muted}; }}\n'
        f'QPushButton[screen="true"]:checked {{ background: {PLATFORM_DEEP}; color: {TICKET}; border-color: {PLATFORM_DEEP}; border-left-color: {SIGNAL}; }}\n'
        f'QPushButton[screen="true"]:disabled {{ background: {band}; color: {muted}; border-color: {band}; border-left-color: {band}; }}\n'
        f'QPushButton[screen="true"]:checked:disabled {{ background: {PLATFORM_DEEP}; color: {STEEL}; border-color: {PLATFORM_DEEP}; border-left-color: {STEEL}; }}\n'
        f'QPushButton[screen="true"]:focus {{ border-color: {ring}; }}\n'
        f"QPushButton#navigationMenuButton {{ min-width: 0px; background: {PLATFORM_DEEP}; color: {TICKET}; border-color: {PLATFORM_DEEP}; border-left-color: {SIGNAL}; }}\n"
        f"QPushButton#navigationMenuButton:focus {{ border-color: {ring}; border-left-color: {SIGNAL}; }}\n"
        f"QToolButton#settingsButton {{ background: transparent; color: {ink}; border: 2px solid transparent; border-radius: 11px; outline: none; }}\n"
        f"QToolButton#settingsButton:hover {{ border-color: {muted}; }}\n"
        f"QToolButton#settingsButton:checked {{ background: {PLATFORM_DEEP}; color: {TICKET}; }}\n"
        f"QToolButton#settingsButton:disabled {{ background: transparent; color: {muted}; border-color: transparent; }}\n"
        f"QToolButton#settingsButton:checked:disabled {{ background: {PLATFORM_DEEP}; color: {STEEL}; }}\n"
        f"QToolButton#settingsButton:focus {{ border-color: {ring}; }}\n"
        f"QPushButton#accountButton {{ background: transparent; color: {ink}; border-color: {muted}; }}\n"
        f"QPushButton#accountButton:disabled {{ background: transparent; color: {muted}; border-color: {PLATFORM_DEEP}; }}\n"
        f"QPushButton#accountButton:hover {{ border-color: {ring}; }}\n"
        f"QPushButton#accountButton:focus {{ border: 3px solid {ring}; }}\n"
        f"QLabel#headerDate {{ color: {ink}; font-weight: 600; padding: 0 6px; }}\n"
        f"QFrame#timerDock QLabel {{ color: {ink}; }}\n"
    )


def _today_stylesheet() -> str:
    return (
        "QWidget#todayScreen, QScrollArea#todayScroll, QScrollArea#todayScroll > QWidget > QWidget { background: transparent; }\n"
        "QLabel#activeTaskTitle { font-weight: 700; font-size: 1.05em; }\n"
        "QLabel#sectionHeading, QLabel#settingsHeading { font-weight: 700; padding-top: 4px; }\n"
        "QLabel#sectionTitle { color: palette(text); font-family: @brand; font-size: 14px; font-weight: 900; letter-spacing: 1px; }\n"
        "QLabel#taskSubtitle { color: palette(text); font-family: @brand; font-size: 9px; letter-spacing: 1px; }\n"
        "QLabel#clockTask, QLabel#breakSuggestion { color: palette(window-text); font-family: @brand; font-size: 24px; font-weight: 700; }\n"
        "QLabel#backToItTitle { color: palette(text); font-family: @brand; font-size: 14px; font-weight: 900; }\n"
        "QLabel#mutedLabel, QLabel#finishedWhen, QLabel#finishedMinutes, QLabel#rowFutureDay { color: palette(text); }\n"
        "QLabel#rowGrip { color: palette(text); font-weight: 900; }\n"
        "QLabel#nowTimeLabel { color: @signal; font-weight: 700; }\n"
        "QFrame#nowRule { color: @signal; background: @signal; max-height: 2px; }\n"
        "QFrame#todayTaskRow { background: transparent; border: none; border-radius: 11px; }\n"
        "QFrame#todayTaskRow[hot='true'] { background: palette(base); }\n"
        "QFrame#mountainsDetailCard { background: palette(base); border: 1px solid @border; border-radius: 11px; }\n"
        "QLabel#mountainsDetailTitle { font-weight: 700; color: palette(text); }\n"
        f"QPushButton#mountainsRangeButton:checked {{ background: {BRAND_TICKET}; color: {BRAND_TRACK}; border-color: {BRAND_TRACK}; }}\n"
        "QListWidget#mountainsPeakList { background: palette(base); color: palette(text); border: 1px solid @border; border-radius: 10px; padding: 4px; }\n"
        f"QPushButton#rowStartButton {{ background: {BRAND_TICKET}; color: {BRAND_TRACK}; border: none; border-radius: 14px; padding: 4px 11px; font-weight: 600; }}\n"
        "QPushButton#rowActionButton { background: transparent; border: none; border-radius: 14px; padding: 4px 8px; font-weight: 600; }\n"
        "QPushButton#rowActionButton:hover { background: palette(alternate-base); }\n"
        "QPushButton#linkButton { background: transparent; border: none; color: palette(text); text-align: left; padding: 2px 4px; }\n"
        "QWidget#typedStartField { background: palette(base); border: 2px solid @border; border-radius: 20px; }\n"
        "QLineEdit#typedStartInput { background: transparent; border: none; padding: 6px 4px; }\n"
        "QLabel#typedStartPreview { color: @placeholder; padding-right: 4px; }\n"
        "QPushButton#typedStartClose { background: transparent; border: 2px solid transparent; border-radius: 10px; padding: 2px 6px; min-height: 0px; }\n"
        "QPushButton#typedStartClose:hover { border-color: @border; }\n"
        "QPushButton#typedStartClose:focus { border: 3px solid @signal; }\n"
        f"QPushButton#primaryButton, QPushButton#dockToggle {{ background: {TICKET}; color: {TRACK}; border-color: {TRACK}; border-radius: 18px; }}\n"
        "QPushButton#dockToggle:focus, QPushButton#dockToggle:hover, QPushButton#primaryButton:hover, QPushButton#primaryButton:focus { border-color: @signal; }\n"
        f"QPushButton#dangerButton {{ color: @danger; border-color: {DANGER}; }}\n"
        f"QPushButton#dangerButton:hover {{ background: {DANGER}; color: {PORCELAIN}; }}\n"
        "QPushButton#dangerButton:focus { border-color: palette(text); }\n"
    )


def _core_stylesheet() -> str:
    return (
        "QWidget#root { background: palette(window); color: palette(window-text); font-family: @brand; font-size: 12px; }\n"
        "QLabel#brand { color: palette(window-text); font-family: @brand; font-size: 24px; font-weight: 900; letter-spacing: 2px; }\n"
        "QPushButton { min-height: 29px; background: palette(button); color: palette(text); border: 2px solid @border; border-radius: 11px; padding: 3px 7px; font-weight: 700; outline: none; }\n"
        "QPushButton:hover { border-color: @steel; }\n"
        "QPushButton:pressed { border-color: @signal; }\n"
        "QPushButton:focus { border: 3px solid @signal; }\n"
        "QPushButton:disabled { color: palette(window-text); border-color: palette(dark); background: palette(midlight); }\n"
        "QPushButton#primaryButton:disabled { color: palette(window-text); border-color: palette(dark); background: palette(midlight); }\n"
        "QPushButton#dangerButton:disabled { color: palette(window-text); border-color: palette(dark); background: palette(midlight); }\n"
        "QPushButton#primaryButton { min-height: 36px; font-size: 14px; }\n"
        "QPushButton#accountButton { min-width: 48px; max-width: 150px; }\n"
        'QPushButton[screen="true"] { min-width: 64px; font-family: @brand; }\n'
        "QToolButton#settingsButton { font-size: 24px; }\n"
        '*[deviceRole="remote"] QPushButton, *[deviceRole="remote"] QComboBox, *[deviceRole="remote"] QPushButton#primaryButton { font-size: 20px; min-height: 48px; }\n'
        "QComboBox, QLineEdit, QPlainTextEdit { min-height: 29px; background: palette(base); color: palette(text); border: 2px solid @border; border-radius: 8px; padding: 2px 6px; placeholder-text-color: @placeholder; }\n"
        "QSpinBox { font-family: @brand; min-height: 29px; background: palette(base); color: palette(text); border: 2px solid @border; padding: 2px 6px; }\n"
        "QSpinBox QLineEdit { border: none; border-radius: 0px; padding: 0px; min-height: 0px; }\n"
        "QComboBox:focus, QLineEdit:focus, QPlainTextEdit:focus, QSpinBox:focus { border: 3px solid @signal; }\n"
        "QCheckBox { spacing: 8px; border: 2px solid transparent; border-radius: 6px; padding: 2px 4px; }\n"
        "QCheckBox:focus { border: 2px solid @signal; }\n"
        "QCheckBox::indicator { border: 2px solid palette(text); background: palette(window); }\n"
        "QCheckBox::indicator:checked { background: @signal; background-clip: content; padding: 2px; }\n"
        "QCheckBox::indicator:disabled { border-color: palette(dark); }\n"
        "QCheckBox::indicator:checked:disabled { background: palette(dark); }\n"
        "QMessageBox { background: palette(window); border: none; }\n"
        "QMessageBox QLabel { background: transparent; border: none; color: palette(window-text); }\n"
        "QStatusBar { background: palette(window); color: palette(window-text); }\n"
    )


def _base_stylesheet(palette: QPalette | None = None) -> str:
    active = palette or QApplication.palette()
    scale = _app_font_scale()
    sheet = _core_stylesheet() + _header_stylesheet(active) + _today_stylesheet()
    sheet = (
        sheet.replace("@brand", BRAND_CSS)
        .replace("font-size: 12px", f"font-size: {9.0 * scale:.1f}pt")
        .replace("font-size: 24px", f"font-size: {18.0 * scale:.1f}pt")
        .replace("font-size: 14px", f"font-size: {10.5 * scale:.1f}pt")
        .replace("font-size: 9px", f"font-size: {6.75 * scale:.1f}pt")
        .replace("@steel", STEEL)
        .replace("@signal", signal_accent(active))
        .replace("@danger", danger_text(active))
        .replace("@border", control_border(active))
        .replace("@placeholder", placeholder_text(active))
    )
    return re.sub(
        r"\b(29|36|64|72|150)px\b",
        lambda m: f"{round(int(m.group(1)) * scale)}px",
        sheet,
    )


class MainWindowViewMixin(
    SyncAttentionWindowMixin,
    BreakNightWindowMixin,
    BreakReturnWindowMixin,
    DeviceRoleWindowMixin,
    TypedStartWindowMixin,
    TodayWindowMixin,
):
    def _build_ui(self) -> None:
        root = QWidget()
        root.setObjectName("root")
        self.setCentralWidget(root)
        self.outer_layout = QVBoxLayout(root)
        self._build_today_journal()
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
        band = QWidget()
        band.setObjectName("headerBand")
        band.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self._header_band = band
        self._band_layout = QVBoxLayout(band)
        self._band_layout.setContentsMargins(0, 0, 0, 0)
        self._band_layout.setSpacing(0)
        header = QHBoxLayout()
        header.setContentsMargins(12, 8, 12, 8)
        self._header_layout = header
        self.navigation = ScreenNavigation(self.strings, self)
        self.screen_group = self.navigation.group
        self.screen_buttons = self.navigation.buttons
        self._nav_scroll = QScrollArea()
        self._nav_scroll.setObjectName("navScroll")
        self._nav_scroll.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._nav_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._nav_scroll.setWidgetResizable(True)
        self._nav_scroll.setSizePolicy(
            QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Ignored
        )
        self._nav_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._nav_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._nav_scroll.setWidget(self.navigation)
        self.date_label = QLabel()
        self.date_label.setObjectName("headerDate")
        header.addWidget(self._nav_scroll)
        header.addWidget(self.date_label)
        header.addStretch(1)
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
        self.settings_button.setIconSize(QSize(24, 24))
        self.settings_button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
        label = self.strings.text("destination.settings")
        self.settings_button.setToolTip(label)
        self.settings_button.setAccessibleName(label)
        self.settings_button.toggled.connect(self._settings_toggled)
        self.account_button = WrappingPushButton(self.strings.text("account.sign_in"))
        self.account_button.setObjectName("accountButton")
        self.account_button.clicked.connect(self._account_action)
        header.addWidget(self.account_button)
        header.addWidget(self.settings_button)

    def _build_pages(self) -> None:
        self.page_stack = PageStack()
        self.today_screen = TodayScreen(self.strings)
        self.mountains_screen = MountainsScreen(
            self.strings, landscape_provider=self.store.history_landscape
        )
        self.network_screen = NetworkScreen(
            self.strings, self.replication_mode, embedded=True
        )
        self.settings_screen = SettingsScreen(
            self.strings, self.settings, self.network_screen
        )
        for screen in self._screens():
            self.page_stack.addWidget(screen)
        self.outer_layout.addWidget(self.page_stack, 1)
        self.timer_dock = TimerDock(self.screen_buttons[0].accessibleName())
        self.outer_layout.addWidget(self.timer_dock)
        self._expose_seams()

    def _screens(self) -> tuple[QWidget, ...]:
        return (self.today_screen, self.mountains_screen, self.settings_screen)

    def _expose_seams(self) -> None:
        self.clock = self.today_screen.clock
        self.primary_button = self.today_screen.primary_button
        self.finish_button = self.today_screen.finish_button
        self.cancel_button = self.today_screen.cancel_button
        self.skip_button = self.today_screen.skip_button
        self.stop_sound_button = self.today_screen.stop_sound_button
        self.duration_spins = self.settings_screen.duration_spins
        self.auto_breaks = self.settings_screen.auto_breaks
        self.network_page = self.network_screen
        for name in (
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
        ):
            setattr(self, name, getattr(self.network_screen, name))

    def _connect_screen_signals(self) -> None:
        self.navigation.screen_requested.connect(self._show_screen)
        self.timer_dock.clock.clicked.connect(lambda: self._show_screen(0))
        self.timer_dock.toggle.clicked.connect(self._toggle_docked_timer)
        self._connect_today_signals()
        self._connect_settings_signals()
        self._connect_network_signals()
        self._build_focus_controls()

    def _connect_settings_signals(self) -> None:
        s = self.settings_screen
        s.duration_changed.connect(self._duration_changed)
        s.auto_breaks_changed.connect(self._auto_breaks_changed)
        s.flow_after_zero_changed.connect(self._set_flow_after_zero)
        s.rain_changed.connect(self._set_rain_enabled)
        s.floating_auto_changed.connect(self._set_auto_floating)
        s.role_changed.connect(lambda role: self.desktop_settings.set_role(role))
        s.shortcuts_requested.connect(lambda: self.desktop_settings.open())

    def _build_focus_controls(self) -> None:
        self._mini = FloatingTimer(None, self.strings.text("window.title"))
        self._auto_floating = False
        self.desktop_settings = DesktopSettings(
            self,
            self.store.path.parent / "desktop.ini",
            self.strings,
            {
                "desktop.primary": self._primary_action,
                "timer.floating": self._toggle_floating_timer,
                "desktop.show": self._show_window,
            },
        )
        self.desktop_settings.accepted.connect(self._sync_settings_from_device)
        self.presets = DurationPresets(
            self.settings_screen.preset_button,
            self.desktop_settings.prefs,
            self.strings,
            self.duration_spins,
        )
        self.presets.apply_requested.connect(self._apply_duration_preset)
        self.presets.save_failed.connect(self.notice.emit)
        self._sync_settings_from_device(render=False)
        self._mini.primary.clicked.connect(lambda: self._primary_action())
        self._mini.finish.clicked.connect(
            lambda: self._issue(self.today_screen._secondary_command)
        )
        action = QAction(self.strings.text("timer.floating"), self)
        action.setShortcut(QKeySequence("Ctrl+Shift+M"))
        action.triggered.connect(self._toggle_floating_timer)
        self.addAction(action)
        self.clock.installEventFilter(self)

    def _sync_settings_from_device(self, *, render: bool = True) -> None:
        ds = self.desktop_settings
        self.settings_screen.sync_device_preferences(
            flow=ds.keep_counting_after_zero,
            rain=ds.rain,
            auto_floating=ds.auto_show,
            role=ds.role,
        )
        if render:
            self._render()

    def _set_flow_after_zero(self, enabled: bool) -> None:
        self.desktop_settings.keep_counting_after_zero = bool(enabled)
        self.desktop_settings.flow_after_zero.setChecked(bool(enabled))
        self.desktop_settings.prefs.setValue("flowAfterZero", bool(enabled))
        self.desktop_settings.prefs.sync()

    def _set_rain_enabled(self, enabled: bool) -> None:
        self.desktop_settings.rain = bool(enabled)
        self.desktop_settings.ambient.setChecked(bool(enabled))
        self.desktop_settings.prefs.setValue("rain", bool(enabled))
        self.desktop_settings.prefs.sync()
        self._render()

    def _set_auto_floating(self, enabled: bool) -> None:
        self.desktop_settings.auto_show = bool(enabled)
        self.desktop_settings.automatic.setChecked(bool(enabled))
        self.desktop_settings.prefs.setValue("automatic", bool(enabled))
        self.desktop_settings.prefs.sync()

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
            QShortcut(QKeySequence("Ctrl+1"), self),
            QShortcut(QKeySequence("Ctrl+2"), self),
            QShortcut(QKeySequence("Ctrl+,"), self),
        ]
        self.shortcuts[0].setAutoRepeat(False)
        app = QApplication.instance()
        if app is not None:
            app.focusChanged.connect(self._update_space_shortcut)
        self._update_space_shortcut()
        self.shortcuts[0].activated.connect(self._shortcut_primary_action)
        self.shortcuts[1].activated.connect(lambda: self._issue("finish"))
        self.shortcuts[2].activated.connect(lambda: self._shortcut_show_screen(0))
        self.shortcuts[3].activated.connect(lambda: self._shortcut_show_screen(1))
        self.shortcuts[4].activated.connect(lambda: self._open_route("settings"))

    def _update_space_shortcut(self) -> None:
        self.shortcuts[0].setEnabled(not self._focused_widget_consumes_space())

    @staticmethod
    def _focused_widget_consumes_space() -> bool:
        widget = QApplication.focusWidget()
        return widget is not None and isinstance(
            widget, (QAbstractButton, QLineEdit, QPlainTextEdit, QComboBox, QSpinBox)
        )

    @staticmethod
    def _focused_widget_is_text_input() -> bool:
        widget = QApplication.focusWidget()
        return widget is not None and isinstance(
            widget, (QLineEdit, QPlainTextEdit, QSpinBox, QComboBox)
        )

    def _shortcut_primary_action(self) -> None:
        if not self._focused_widget_consumes_space():
            self._primary_action()

    def _shortcut_show_screen(self, index: int) -> None:
        if not self._focused_widget_is_text_input():
            self.navigation.screen_requested.emit(index)

    def _open_route(self, route: str | int) -> None:
        self._display_screen(route)

    def _settings_toggled(self, visible: bool) -> None:
        if visible:
            self._display_screen(2)
        elif self.page_stack.currentIndex() == 2:
            self._display_screen(0)

    def _display_screen(self, index: int | str) -> None:
        resolved, focus_sync = resolve_route(index)
        if resolved != 0:
            self._flush_today_pending_delete()
        self.page_stack.show_page(resolved)
        self.navigation.select(resolved)
        self.settings_button.blockSignals(True)
        self.settings_button.setChecked(resolved == 2)
        self.settings_button.blockSignals(False)
        if focus_sync:
            self.settings_screen.focus_sync_section()
        self._schedule_nav_reflow()
        self._render()
        if resolved == 0:
            self.primary_button.setFocus(Qt.FocusReason.ShortcutFocusReason)
        elif resolved == 1:
            self.mountains_screen.setFocus(Qt.FocusReason.ShortcutFocusReason)
        elif resolved == 2:
            if focus_sync:
                self.replication_mode_combo.setFocus(Qt.FocusReason.ShortcutFocusReason)
                self.settings_screen.focus_sync_section()
            else:
                self.settings_button.setFocus(Qt.FocusReason.ShortcutFocusReason)
                self._scroll_settings_to_top()
                QTimer.singleShot(0, self, self._scroll_settings_to_top)

    def _scroll_settings_to_top(self) -> None:
        if getattr(self, "_closed", False):
            return
        try:
            screen = getattr(self, "settings_screen", None)
            if screen is not None:
                screen.verticalScrollBar().setValue(0)
        except RuntimeError:
            return

    def _apply_responsive_layout(self) -> None:
        compact = self.width() < 520 or self.height() < 540
        if compact != self._compact:
            self._compact = compact
            self.outer_layout.setContentsMargins(12, 6 if compact else 8, 12, 8)
            self.outer_layout.setSpacing(6 if compact else 10)
            self._header_layout.setContentsMargins(
                12,
                0 if compact else 8,
                12,
                0 if compact else 8,
            )
        self.today_screen.apply_responsive_layout(self.width(), self.height())

    def _fit_default_width_to_navigation(self) -> None:
        self.centralWidget().ensurePolished()
        need_row, _need_menu = self.navigation.measured_nav_needs()
        width = max(self.width(), need_row + self._header_chrome_width(include_date=False))
        height = self.height()
        available = self._available_screen_width()
        if available > 0:
            width = min(width, available)
        avail_size = self._available_screen_size()
        if avail_size.height() > 0:
            height = min(height, avail_size.height())
        if width != self.width() or height != self.height():
            self.resize(width, height)
        self._schedule_nav_reflow()

    def _available_screen_width(self) -> int:
        return self._available_screen_size().width()

    @staticmethod
    def _available_screen_size() -> QSize:
        try:
            screen = QApplication.primaryScreen()
            return screen.availableGeometry().size() if screen is not None else QSize(0, 0)
        except RuntimeError:
            return QSize(0, 0)

    def _schedule_nav_reflow(self) -> None:
        timer = getattr(self, "_nav_reflow_timer", None)
        if timer is None:
            timer = QTimer(self)
            timer.setSingleShot(True)
            timer.timeout.connect(self._reflow_navigation)
            self._nav_reflow_timer = timer
        if not timer.isActive():
            timer.start()

    def _reflow_navigation(self) -> None:
        navigation = getattr(self, "navigation", None)
        central = self.centralWidget()
        if navigation is None or central is None or central.width() <= 0:
            return
        need_row, need_menu = navigation.measured_nav_needs()
        avail_no_date = self._header_nav_avail(include_date=False)
        avail_with_date = self._header_nav_avail(include_date=True)
        show_date = avail_with_date > 0 and need_row <= avail_with_date
        if hasattr(self, "date_label"):
            self.date_label.setVisible(show_date)
        avail = avail_with_date if show_date else avail_no_date
        if avail > 0 and self._fit_account_label_for_row(need_row - avail):
            navigation.set_nav_mode("row")
            width = need_row
        else:
            navigation.set_nav_mode("menu")
            if need_menu > avail and self._fit_account_label_for_row(need_menu - avail):
                avail = self._header_nav_avail(
                    include_date=False, wrapped_account=True
                )
            elif avail < 48:
                self._wrap_account_for_menu(48 - avail)
                avail = self._header_nav_avail(
                    include_date=False, wrapped_account=True
                )
            width = min(need_menu, max(1, avail))
            navigation.fit_menu_label(width)
        self._sync_nav_extent(navigation, width)

    def _wrap_account_for_menu(self, shortfall: int) -> None:
        account = getattr(self, "account_button", None)
        if account is None or shortfall <= 0:
            return
        one_line = self._action_need(account)
        account.set_width_budget(max(1, one_line - shortfall))

    def _fit_account_label_for_row(self, shortfall: int) -> bool:
        account = getattr(self, "account_button", None)
        if account is None:
            return shortfall <= 0
        budget = self._account_wrap_budget(account, shortfall)
        account.set_width_budget(budget)
        return shortfall <= 0 or budget is not None

    def _account_wrap_budget(self, account: WrappingPushButton, shortfall: int) -> int | None:
        if shortfall <= 0:
            return None
        budget = self._action_need(account) - shortfall
        if budget <= 0:
            return None
        if account.hint_for_label(account.text(), budget).width() > budget:
            return None
        return budget

    def _sync_nav_extent(self, navigation: ScreenNavigation, width: int) -> None:
        scroll = getattr(self, "_nav_scroll", None)
        if scroll is None:
            return
        scroll.setMinimumWidth(width)
        scroll.setMinimumHeight(navigation.minimumSizeHint().height())
        self._keep_header_whole(self.minimumHeight())

    def _keep_header_whole(self, minimum_height: int) -> None:
        margins = self.outer_layout.contentsMargins()
        chrome = margins.top() + margins.bottom() + self.outer_layout.spacing()
        self._band_layout.activate()
        if not self.timer_dock.isHidden():
            chrome += self.timer_dock.minimumSizeHint().height() + self.outer_layout.spacing()
        header = self._header_band.minimumSizeHint().height()
        self.page_stack.setMinimumHeight(max(0, minimum_height - chrome - header))

    def _header_nav_avail(
        self, *, include_date: bool = False, wrapped_account: bool = False
    ) -> int:
        central = self.centralWidget()
        if central is None or central.width() <= 0:
            return 0
        return central.width() - self._header_chrome_width(
            include_date=include_date, wrapped_account=wrapped_account
        )

    def _header_chrome_width(
        self, *, include_date: bool = False, wrapped_account: bool = False
    ) -> int:
        margins = self.outer_layout.contentsMargins()
        band = self._header_layout.contentsMargins()
        chrome = margins.left() + margins.right() + band.left() + band.right()
        gap = self._header_gap()
        chrome += 3 * gap
        if include_date and hasattr(self, "date_label") and self.date_label.text():
            chrome += self.date_label.sizeHint().width() + gap
        chrome += self._action_need(getattr(self, "settings_button", None))
        chrome += self._action_need(
            getattr(self, "account_button", None), use_budget=wrapped_account
        )
        return chrome

    @staticmethod
    def _action_need(action: QWidget | None, *, use_budget: bool = False) -> int:
        if action is None or action.isHidden():
            return 0
        try:
            hint = (
                action.one_line_size_hint()
                if isinstance(action, WrappingPushButton) and not use_budget
                else action.sizeHint()
            )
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
            return max(0, self.style().pixelMetric(QStyle.PixelMetric.PM_LayoutHorizontalSpacing))
        except RuntimeError:
            return 0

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

    def eventFilter(self, watched: Any, event: QEvent) -> bool:
        if self._device_role == "dial":
            event_type = event.type()
            if event_type in (QEvent.Type.MouseMove, QEvent.Type.HoverMove):
                self._show_clock_controls()
            elif (
                event_type == QEvent.Type.MouseButtonPress
                and isinstance(event, QMouseEvent)
                and event.button() == Qt.MouseButton.LeftButton
            ):
                self._show_clock_controls()
        return super().eventFilter(watched, event)

    def _start_board_task(self, task_id: str | None) -> None:
        if self._render_timer_state().active or self._history_resolution_active:
            return
        self.store.set_selected_task_id(task_id)
        if self._selected_phase() != "focus":
            self._select_phase("focus")
        self._load_state()
        self._primary_action()
        if self._render_timer_state().active:
            self._show_screen(0)

    def _render_data_key(self) -> tuple[Any, ...]:
        return (
            getattr(self, "_state_generation", 0),
            id(self.history),
            len(self.history),
            id(self.tasks),
            len(self.tasks),
            len(self.completions.done),
            self._pending_delete_id,
            self.settings.get("selectedTaskId"),
            self._history_resolution_active,
            self._sync_route_active(),
            date.today(),
        )

    def _render(self) -> None:
        state = self._render_timer_state()
        self._render_personalization(state)
        data_key = self._render_data_key()
        tick_fast = (
            getattr(self, "_tick_only_render", False)
            and data_key == getattr(self, "_last_full_render_key", None)
        )
        focus_count = (
            getattr(self, "_cached_focus_count", None)
            if tick_fast
            else completed_focus_count_for_day(self.history)
        )
        self._cached_focus_count = focus_count
        self.today_screen.render_clock(state, self.history, focus_count=focus_count)
        self._update_tray_progress(state.display_progress, state.active)
        self.today_screen.render_controls(
            state,
            selected_phase=self._selected_phase(),
            mutations_enabled=not self._history_resolution_active,
            sound_active=self._sound_active,
            skip_destination=self._skip_destination(state),
        )
        self._render_active_context(state)
        self._render_tray(
            state.status,
            state.remaining,
            self.today_screen.status_labels(),
            time_text=state.display_time_text,
            in_flow=state.in_flow,
        )
        if not tick_fast:
            self._render_day_and_secondary_views(state, data_key)
        self._render_break_moment(state)
        self._render_flow_reached_alert(state)
        self._render_completion_notification(state.source_timer, state.status)
        self._follow_break_sky(state.source_timer)
        self._render_device_role(state)

    def _render_day_and_secondary_views(
        self, state: TimerRenderState, data_key: Any
    ) -> None:
        self.date_label.setText(date.today().strftime("%A %d"))
        plan = self._current_day_plan()
        self.today_screen.render_day(
            plan=plan,
            tasks=self._visible_today_tasks(),
            done_ids=self.completions.done,
            history=self.history,
            known_tasks=self.known_tasks,
            now_ms=state.now_ms,
            dimmed=in_break(state.source_timer),
        )
        self._sync_mountains_theme(state)
        self.mountains_screen.render(self.history, self.known_tasks, now_ms=state.now_ms)
        self.settings_screen.set_mutations_enabled(not self._history_resolution_active)
        self.settings_screen.pattern_scope.setText(
            self.strings.text("pattern.next_scope") if state.active else ""
        )
        self._render_network()
        self._last_full_render_key = data_key
        if hasattr(self, "typed_start_field"):
            self.typed_start_field.setEnabled(not self._history_resolution_active)
            if self.typed_start_field.text():
                self.typed_start_field.refresh_preview()

    def _sync_mountains_theme(self, state: TimerRenderState) -> None:
        phase = state.source_timer.get("phase") if in_break(state.source_timer) else "focus"
        theme = (
            LONG_BREAK
            if phase == "long_break"
            else SHORT_BREAK if phase == "short_break" else FOCUS
        )
        self.mountains_screen.set_theme(theme)

    def _render_active_context(self, state: TimerRenderState) -> None:
        title = self._focus_task_title(state)
        self.clock.set_task_text(title)
        self.today_screen.remote_task.setText(
            title if self._device_role == "remote" else ""
        )
        phase_label = (
            self.strings.text("phase.flow")
            if state.in_flow
            else self.strings.text(f"phase.{state.display_timer['phase']}")
        )
        self.today_screen.render_remote_summary(phase_label, state.display_time_text)
        self._mini.render(
            self.clock.time_text, title, self.primary_button, self.finish_button
        )
        show_dock = state.active and self.page_stack.currentIndex() != 0
        if self.timer_dock.isHidden() == show_dock:
            self.timer_dock.setVisible(show_dock)
            reveal(self.timer_dock)
        if show_dock:
            context = title or self.strings.text(
                f"phase.{state.display_timer['phase']}"
            )
            self.timer_dock.update_timer(
                state.display_timer, self.clock.time_text, context, self.primary_button
            )

    def _focus_task_title(self, state: TimerRenderState) -> str:
        if state.display_timer.get("phase") != "focus":
            return ""
        if state.active:
            task_id = state.display_timer.get("taskId")
            return next(
                (t["title"] for t in self.tasks if t["id"] == task_id),
                self.known_tasks.get(task_id, {}).get("title", "") if task_id else "",
            )
        task_id = self.settings.get("selectedTaskId")
        return next((t["title"] for t in self.tasks if t["id"] == task_id), "")

    def _render_personalization(self, state: TimerRenderState) -> None:
        self.ambience.set_running(
            self.desktop_settings.rain
            and state.status == "running"
            and (state.remaining > 0 or state.in_flow)
            and state.display_timer.get("phase") == "focus"
            and not self._sound_active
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
        return build_timer_render_state(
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
            return self.store.break_length_ms(display_phase, durations_ms, self.history)
        except (OSError, sqlite3.Error, SharedCoreError, ValueError):
            return None

    def _guarded_timer_now_ms(self, source_timer: dict[str, Any]) -> int:
        try:
            now_ms = self.store.effective_timer_now_ms(source_timer)
        except (OSError, sqlite3.Error, SharedCoreError) as error:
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
        if state.active:
            return None
        return self._core_destination(self._selected_phase(), self._fallback_timer_now_ms())

    def _core_destination(self, phase: str, now_ms: int) -> str | None:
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
        if self._skip_destination(self._render_timer_state()) is not None:
            self._skip_to_next_phase()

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

    def _sync_route_active(self) -> bool:
        return sync_route_active(
            self.replication_mode, signed_in=bool(self.cloud.authenticated)
        )

    def _bind_board_workspace(self) -> dict[str, Any] | None:
        room = self._cached_iroh_room_value()
        account = (
            self.user.get("id")
            if isinstance(getattr(self, "user", None), dict)
            else None
        )
        room_id = (
            (room or {}).get("roomId", "")
            if self.replication_mode == "iroh"
            else None
        )
        self._use_board_workspace(room_id, account)
        return room

    def _render_network(self) -> None:
        if not hasattr(self, "network_screen"):
            return
        room = self._bind_board_workspace()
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

    def _iroh_save_status_message(self, waiting: int) -> str:
        if not self._has_sync_destination():
            return self.strings.text("sync.local")
        last_sync = self._last_synced_text("sync.last_synced")
        if waiting > 0:
            queue_text = self.strings.plural("settings.sync_queue", waiting)
            prefix = last_sync or self.strings.text("settings.sync_never")
            return f"{prefix} · {queue_text}"
        if last_sync:
            return f"{last_sync} · {self.strings.text('settings.sync_caught_up')}"
        return self._iroh_status or self.strings.text("settings.sync_never")

    def _save_status_message(self) -> tuple[str, int]:
        raw_plans = self.store.pending_task_plan_count()
        plan_waiting = raw_plans if isinstance(raw_plans, int) else 0
        journal = getattr(self, "completions", None)
        waiting = getattr(self, "_waiting", 0) + plan_waiting
        if journal is not None and journal.blocked:
            return self.strings.text("task.save_failed"), waiting
        if self.replication_mode == "iroh":
            return self._iroh_save_status_message(waiting), waiting
        if self.replication_mode != "centralized" or not self.cloud.authenticated:
            return self.strings.text("sync.local"), waiting
        locally_saved = False
        if journal is not None and journal.pending:
            task_ids = {task["id"].lower() for task in self.tasks}
            count = len(journal.pending & task_ids)
            if journal.local_only:
                locally_saved = count > 0
            else:
                waiting += count
        synced = bool(getattr(self, "_account_synced", False))
        detail = self._sync_detail(waiting, synced)
        message = detail or (
            self.strings.text("sync.saved") if synced else self.strings.text("sync.local")
        )
        if locally_saved:
            message += " · " + self.strings.text("sync.completion_local")
        if getattr(self, "_completion_error", ""):
            message += " · " + self._completion_error
        return message, waiting

    def _render_save_status(self) -> None:
        message, waiting = self._save_status_message()
        self.network_screen.set_save_status(message)
        if hasattr(self, "settings_screen"):
            journal = getattr(self, "completions", None)
            if journal is not None and journal.blocked:
                self.settings_screen.set_sync_health(
                    last_sync_text="",
                    queue_count=0,
                    summary_text=message,
                )
            elif not self._has_sync_destination():
                self.settings_screen.set_sync_health(
                    last_sync_text="",
                    queue_count=0,
                    summary_text=self.strings.text("sync.local"),
                )
            elif self.replication_mode == "iroh":
                self.settings_screen.set_sync_health(
                    last_sync_text="",
                    queue_count=0,
                    summary_text=message,
                )
            else:
                has_completion_warning = bool(
                    getattr(self, "_completion_error", "")
                    or (journal is not None and journal.local_only and journal.pending)
                )
                last_sync = (
                    self._last_synced_text("sync.last_synced")
                    or self.strings.text("settings.sync_never")
                )
                self.settings_screen.set_sync_health(
                    last_sync_text="" if has_completion_warning else last_sync,
                    queue_count=0 if has_completion_warning else waiting,
                    summary_text=message if has_completion_warning else None,
                )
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

    def _cached_iroh_room_value(self) -> dict[str, Any] | None:
        try:
            room = self.store.iroh_room()
        except SecureStoreError as error:
            if should_capture_secure_store_error(error):
                if should_capture_room_read_failure(error):
                    capture_exception(error)
            return getattr(self, "_cached_iroh_room", None)
        except (OSError, sqlite3.Error) as error:
            if should_capture_room_read_failure(error):
                capture_exception(error)
            return getattr(self, "_cached_iroh_room", None)
        except (ValueError, KeyError):
            # validation stays silent; corrupt room metadata falls back to cached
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
        self, source_timer: dict[str, Any], status: str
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

    @staticmethod
    def _stylesheet(palette: QPalette | None = None) -> str:
        return _base_stylesheet(palette)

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
        day = QApplication.palette()
        day_sheet = "\n".join(
            (self._stylesheet(day), NetworkScreen.stylesheet(day))
        )
        self.setStyleSheet(day_sheet)
        central = self.centralWidget()
        if central is not None:
            night = self._night_stylesheet(day_sheet)
            central.setStyleSheet("" if night == day_sheet else night)
            central.setAutoFillBackground(True)
        self.setPalette(palette)
        self._schedule_nav_reflow()

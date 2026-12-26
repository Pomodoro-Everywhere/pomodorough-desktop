"""The main window as a whole app, a clock, or a remote (DESIGN 6)."""

from __future__ import annotations

from typing import Any

from PySide6.QtCore import QTimer, Qt
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import QApplication

from .device_role import CLOCK_CONTROLS_MS, DEFAULT_ROLE
from .screen_awake import ScreenAwake
from .wrapping_push_button import WrappingPushButton


class DeviceRoleWindowMixin:
    """Changing the role only rearranges this window: it never sends a timer command."""

    _device_role = DEFAULT_ROLE

    def _build_device_role(self: Any) -> None:
        self._device_role = DEFAULT_ROLE
        self._full_geometry = None
        self._screen_awake = ScreenAwake()
        self._clock_controls_timer = QTimer(self)
        self._clock_controls_timer.setSingleShot(True)
        self._clock_controls_timer.setInterval(CLOCK_CONTROLS_MS)
        self._clock_controls_timer.timeout.connect(self._hide_clock_controls)
        self.role_back_button = WrappingPushButton(self.strings.text("role.back"))
        self.role_back_button.setObjectName("roleBack")
        self.role_back_button.setToolTip(self.strings.text("role.back_hint"))
        self.role_back_button.clicked.connect(lambda: self.desktop_settings.set_role(DEFAULT_ROLE))
        self.role_back_button.hide()
        self.outer_layout.insertWidget(0, self.role_back_button)
        self._leave_clock = QShortcut(QKeySequence(Qt.Key.Key_Escape), self)
        self._leave_clock.setEnabled(False)
        self._leave_clock.activated.connect(lambda: self.desktop_settings.set_role(DEFAULT_ROLE))
        self.desktop_settings.role_changed.connect(self._apply_device_role)

    def _apply_device_role(self: Any, role: str) -> None:
        previous = self._device_role
        if role == previous:
            return
        self._device_role = role
        if previous == DEFAULT_ROLE and role != DEFAULT_ROLE:
            self._full_geometry = self.saveGeometry()
        if role != DEFAULT_ROLE:
            self._restore_settings = False
            self.settings_button.setChecked(False)
        self._display_screen(0)
        screen = self.today_screen
        screen.set_device_role(role)
        self._header_band.setVisible(role == DEFAULT_ROLE)
        self.role_back_button.setVisible(role == "remote")
        self._leave_clock.setEnabled(role == "dial")
        screen.clock.setVisible(role != "remote")
        screen.controls_panel.setVisible(role != "dial")
        screen.day_column.setVisible(role == DEFAULT_ROLE)
        screen.type_to_start_button.setVisible(role == DEFAULT_ROLE)
        self._configure_clock_pointer_tracking(role == "dial")
        if role != DEFAULT_ROLE and hasattr(self, "typed_start_field"):
            self.typed_start_field.clear_input()
            self.typed_start_field.hide()
        if role == "dial" and QApplication.focusWidget() is not None:
            QApplication.focusWidget().clearFocus()
        if hasattr(self, "_sync_settings_from_device"):
            self._sync_settings_from_device(render=False)
        # The remote stacks its controls in one column; see
        # _apply_responsive_layout.
        self._landscape = None
        self._clock_controls_timer.stop()
        self.setProperty("deviceRole", role)
        self._palette_key = None
        self._refresh_stylesheet()
        self._place_role_window(previous, role)
        self._apply_responsive_layout()
        self._render()

    def _configure_clock_pointer_tracking(self: Any, active: bool) -> None:
        targets = (
            self,
            self.today_screen,
            self.today_screen.scroll.viewport(),
            self.today_screen.clock,
        )
        for widget in targets:
            widget.setMouseTracking(active)
            widget.setAttribute(Qt.WidgetAttribute.WA_Hover, active)
            if widget is not self and widget is not self.today_screen.clock:
                if active:
                    widget.installEventFilter(self)
                else:
                    widget.removeEventFilter(self)

    def _place_role_window(self: Any, previous: str, role: str) -> None:
        state = self.windowState() & ~Qt.WindowState.WindowFullScreen
        if role == "dial":
            state |= Qt.WindowState.WindowFullScreen
        self.setWindowState(state)
        if role == "remote":
            # Measure after the large-control style has reached the layout.
            self.centralWidget().layout().activate()
            self.resize(self.sizeHint())
        elif role == DEFAULT_ROLE and previous != DEFAULT_ROLE and self._full_geometry:
            self.restoreGeometry(self._full_geometry)

    def _show_clock_controls(self: Any) -> None:
        """A tap on the clock shows its controls and the way back for a while."""
        if self._device_role != "dial":
            return
        self.today_screen.controls_panel.show()
        self.role_back_button.show()
        self._clock_controls_timer.start()

    def _hide_clock_controls(self: Any) -> None:
        if self._device_role != "dial":
            return
        self.today_screen.controls_panel.hide()
        self.role_back_button.hide()

    def _render_device_role(self: Any, state: Any) -> None:
        clock = self._device_role == "dial"
        task = self.today_screen.remote_task
        task.setVisible(self._device_role == "remote" and bool(task.text()))
        if clock and state.active:
            self._screen_awake.hold()
        else:
            self._screen_awake.release()

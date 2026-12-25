"""Unified Settings page: Durations & breaks, Flow & device, and Sync."""

from __future__ import annotations

from typing import Any

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QApplication,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

from . import __version__
from .core import PHASES
from .device_role import ROLES
from .eliding_combo import ElidingComboBox
from .localization import Strings
from .network_screen import NetworkScreen
from .wrapping_check_box import WrappingCheckBox
from .wrapping_push_button import WrappingPushButton


def _coerced_minutes(raw: Any, phase: str) -> int:
    default = int(PHASES[phase]["default_minutes"])
    if isinstance(raw, bool):
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return default
    return value if 1 <= value <= 180 else default


class SettingsScreen(QScrollArea):
    """Holds durations, breaks, flow, role, appearance, and Sync (account + rooms)."""

    duration_changed = Signal(str, int)
    auto_breaks_changed = Signal(bool)
    flow_after_zero_changed = Signal(bool)
    rain_changed = Signal(bool)
    floating_auto_changed = Signal(bool)
    role_changed = Signal(str)
    shortcuts_requested = Signal()

    def __init__(
        self,
        strings: Strings,
        settings: dict[str, Any],
        network_screen: NetworkScreen | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.strings = strings
        self.network_screen = network_screen
        self.setObjectName("settingsScreen")
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setWidgetResizable(True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        body = QWidget()
        layout = QVBoxLayout(body)
        layout.setContentsMargins(20, 16, 20, 20)
        layout.setSpacing(14)
        title = QLabel(strings.text("settings.title"))
        title.setObjectName("sectionTitle")
        layout.addWidget(title)
        self._build_durations_section(layout, settings)
        self._build_flow_device_section(layout)
        self._build_sync_section(layout)
        self.version_label = QLabel(strings.text("pattern.version", version=__version__))
        self.version_label.setObjectName("privacyNotice")
        layout.addWidget(self.version_label)
        if self.network_screen is None:
            layout.addStretch(1)
        self.setWidget(body)
        self._connect_focus_scroll()

    def _build_durations_section(
        self, layout: QVBoxLayout, settings: dict[str, Any]
    ) -> None:
        heading = QLabel(self.strings.text("settings.section.durations"))
        heading.setObjectName("settingsHeading")
        layout.addWidget(heading)
        self.pattern_scope = QLabel()
        self.pattern_scope.setObjectName("mutedLabel")
        self.pattern_scope.setWordWrap(True)
        layout.addWidget(self.pattern_scope)
        form = QFormLayout()
        form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        self.duration_spins: dict[str, QSpinBox] = {}
        durations = settings.get("durations", {}) if isinstance(settings, dict) else {}
        if not isinstance(durations, dict):
            durations = {}
        for phase in ("focus", "short_break", "long_break"):
            spin = QSpinBox()
            spin.setRange(1, 180)
            spin.setSuffix(
                " " + self.strings.text("duration.minutes", minutes="").strip()
            )
            spin.setAccessibleName(
                self.strings.text(
                    "pattern.duration_accessible",
                    phase=self.strings.text(f"phase.{phase}"),
                )
            )
            spin.setValue(_coerced_minutes(durations.get(phase), phase))
            spin.valueChanged.connect(
                lambda value, p=phase: self.duration_changed.emit(p, int(value))
            )
            self.duration_spins[phase] = spin
            form.addRow(self.strings.text(f"phase.{phase}"), spin)
        layout.addLayout(form)
        self.preset_button = WrappingPushButton(self.strings.text("preset.title"))
        layout.addWidget(self.preset_button)
        self.auto_breaks = WrappingCheckBox(self.strings.text("pattern.auto_breaks"))
        self.auto_breaks.setChecked(bool(settings.get("autoStartBreaks", False)))
        self.auto_breaks.toggled.connect(self.auto_breaks_changed.emit)
        layout.addWidget(self.auto_breaks)

    def _build_flow_device_section(self, layout: QVBoxLayout) -> None:
        heading = QLabel(self.strings.text("settings.section.flow_device"))
        heading.setObjectName("settingsHeading")
        layout.addWidget(heading)
        self.flow_after_zero = WrappingCheckBox(
            self.strings.text("desktop.flow_after_zero")
        )
        self.flow_after_zero.toggled.connect(self.flow_after_zero_changed.emit)
        layout.addWidget(self.flow_after_zero)
        self.rain_checkbox = WrappingCheckBox(self.strings.text("desktop.rain"))
        self.rain_checkbox.toggled.connect(self.rain_changed.emit)
        layout.addWidget(self.rain_checkbox)
        self.floating_checkbox = WrappingCheckBox(self.strings.text("desktop.automatic"))
        self.floating_checkbox.toggled.connect(self.floating_auto_changed.emit)
        layout.addWidget(self.floating_checkbox)
        role_form = QFormLayout()
        role_form.setRowWrapPolicy(QFormLayout.RowWrapPolicy.WrapLongRows)
        self.role_choice = ElidingComboBox()
        self.role_choice.setAccessibleName(self.strings.text("role.title"))
        for role in ROLES:
            self.role_choice.addItem(self.strings.text(f"role.{role}"), role)
        self.role_choice.currentIndexChanged.connect(self._on_role_selected)
        role_form.addRow(self.strings.text("role.title"), self.role_choice)
        layout.addLayout(role_form)
        self.shortcuts_button = QPushButton(
            self.strings.text("settings.shortcuts_button")
        )
        self.shortcuts_button.clicked.connect(self.shortcuts_requested.emit)
        layout.addWidget(self.shortcuts_button)

    def _build_sync_section(self, layout: QVBoxLayout) -> None:
        self.sync_heading = QLabel(self.strings.text("settings.section.sync"))
        self.sync_heading.setObjectName("settingsHeading")
        layout.addWidget(self.sync_heading)
        summary_row = QHBoxLayout()
        self.sync_health_label = QLabel()
        self.sync_health_label.setObjectName("mutedLabel")
        self.sync_health_label.setWordWrap(True)
        summary_row.addWidget(self.sync_health_label, 1)
        layout.addLayout(summary_row)
        if self.network_screen is not None:
            self.network_screen.setSizePolicy(
                QSizePolicy.Policy.Expanding, QSizePolicy.Policy.MinimumExpanding
            )
            layout.addWidget(self.network_screen, 1)

    def _connect_focus_scroll(self) -> None:
        try:
            app = QApplication.instance()
            if app is not None:
                app.focusChanged.connect(self._ensure_focus_visible)
        except (RuntimeError, TypeError):
            pass

    def _ensure_focus_visible(self, _old: object, now: object) -> None:
        if not isinstance(now, QWidget):
            return
        try:
            if self.isAncestorOf(now):
                self.ensureWidgetVisible(now)
        except RuntimeError:
            pass

    def _on_role_selected(self, _index: int) -> None:
        role = self.role_choice.currentData()
        if isinstance(role, str) and role:
            self.role_changed.emit(role)

    def sync_device_preferences(
        self, *, flow: bool, rain: bool, auto_floating: bool, role: str
    ) -> None:
        for box, val in (
            (self.flow_after_zero, flow),
            (self.rain_checkbox, rain),
            (self.floating_checkbox, auto_floating),
        ):
            box.blockSignals(True)
            box.setChecked(val)
            box.blockSignals(False)
        self.role_choice.blockSignals(True)
        if role in ROLES:
            self.role_choice.setCurrentIndex(ROLES.index(role))
        self.role_choice.blockSignals(False)

    def refresh_durations(self, settings: dict[str, Any]) -> None:
        raw = settings.get("durations", {}) if isinstance(settings, dict) else {}
        durations = raw if isinstance(raw, dict) else {}
        for phase, spin in self.duration_spins.items():
            spin.blockSignals(True)
            spin.setValue(_coerced_minutes(durations.get(phase), phase))
            spin.blockSignals(False)

    refresh_duration_spins = refresh_durations

    def refresh_auto_breaks(self, settings: dict[str, Any]) -> None:
        self.auto_breaks.blockSignals(True)
        self.auto_breaks.setChecked(bool(settings.get("autoStartBreaks", False)))
        self.auto_breaks.blockSignals(False)

    def set_mutations_enabled(self, enabled: bool) -> None:
        for spin in self.duration_spins.values():
            spin.setEnabled(enabled)
        self.preset_button.setEnabled(enabled)
        self.auto_breaks.setEnabled(enabled)

    def set_sync_health(self, *, last_sync_text: str, queue_count: int) -> None:
        queue_text = (
            self.strings.plural("settings.sync_queue", queue_count)
            if queue_count > 0
            else self.strings.text("settings.sync_caught_up")
        )
        self.sync_health_label.setText(f"{last_sync_text} · {queue_text}")

    def focus_sync_section(self) -> None:
        if self.network_screen is not None:
            self.ensureWidgetVisible(self.network_screen, 0, 24)
        self.ensureWidgetVisible(self.sync_heading, 0, 24)
        bar = self.verticalScrollBar()
        bar.setValue(min(bar.maximum(), self.sync_heading.y()))

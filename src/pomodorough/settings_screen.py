"""Unified Settings page: Durations & breaks, Flow & device, and Sync."""

from __future__ import annotations

from typing import Any

from PySide6.QtCore import QPointF, Qt, Signal
from PySide6.QtGui import QPainter, QPainterPath, QPalette, QWheelEvent
from PySide6.QtWidgets import (
    QApplication,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QStyle,
    QStyleOptionSpinBox,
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


class _ArrowSpinBox(QSpinBox):
    """QSpinBox that paints legible vector up/down triangles on KDE/Fusion."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

    def wheelEvent(self, event: QWheelEvent) -> None:
        if not self.hasFocus():
            event.ignore()
            return
        super().wheelEvent(event)

    def paintEvent(self, event: Any) -> None:
        super().paintEvent(event)
        option = QStyleOptionSpinBox()
        self.initStyleOption(option)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        role = QPalette.ColorRole.Text if self.isEnabled() else QPalette.ColorRole.Dark
        painter.setBrush(self.palette().color(role))
        style = self.style()
        for sub, direction in (
            (QStyle.SubControl.SC_SpinBoxUp, -1),
            (QStyle.SubControl.SC_SpinBoxDown, 1),
        ):
            rect = style.subControlRect(QStyle.ComplexControl.CC_SpinBox, option, sub, self)
            if rect.isValid() and rect.width() > 2 and rect.height() > 2:
                self._paint_triangle(painter, rect, direction)

    @staticmethod
    def _paint_triangle(painter: QPainter, rect: Any, direction: int) -> None:
        cx = rect.center().x()
        cy = rect.center().y()
        half_w = max(2.5, min(rect.width() * 0.28, 4.5))
        half_h = max(2.0, min(rect.height() * 0.24, 3.2))
        path = QPainterPath()
        if direction < 0:
            path.moveTo(QPointF(cx, cy - half_h))
            path.lineTo(QPointF(cx + half_w, cy + half_h))
            path.lineTo(QPointF(cx - half_w, cy + half_h))
        else:
            path.moveTo(QPointF(cx - half_w, cy - half_h))
            path.lineTo(QPointF(cx + half_w, cy - half_h))
            path.lineTo(QPointF(cx, cy + half_h))
        path.closeSubpath()
        painter.drawPath(path)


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
        self._body = body
        self.setWidget(body)
        self.viewport().installEventFilter(self)
        self._connect_focus_scroll()

    def eventFilter(self, watched: Any, event: Any) -> bool:
        try:
            if watched is self.viewport() and event.type() in (
                event.Type.Resize,
                event.Type.LayoutRequest,
            ):
                self._reflow_to_viewport()
            return super().eventFilter(watched, event)
        except RuntimeError:
            return False

    def changeEvent(self, event: Any) -> None:
        super().changeEvent(event)
        if event.type() in (event.Type.FontChange, event.Type.ApplicationFontChange):
            self._reflow_to_viewport()

    def _reflow_to_viewport(self) -> None:
        margins = self._body.layout().contentsMargins()
        width = max(0, self.viewport().width() - margins.left() - margins.right())
        least = min(self.role_choice.minimumSizeHint().width(), width)
        if self.role_choice.minimumWidth() != least:
            self.role_choice.setMinimumWidth(least)
        self.shortcuts_button.set_width_budget(width)
        self.preset_button.set_width_budget(width)
        if self.network_screen is not None:
            self.network_screen.set_available_width(width)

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
            spin = _ArrowSpinBox()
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
        self.shortcuts_button = WrappingPushButton(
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
                QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred
            )
            layout.addWidget(self.network_screen)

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

    def set_sync_health(
        self,
        *,
        last_sync_text: str,
        queue_count: int,
        summary_text: str | None = None,
    ) -> None:
        if summary_text is not None:
            self.sync_health_label.setText(summary_text)
            return
        if queue_count > 0:
            queue_text = self.strings.plural("settings.sync_queue", queue_count)
            self.sync_health_label.setText(f"{last_sync_text} · {queue_text}")
            return
        if last_sync_text == self.strings.text("settings.sync_never"):
            self.sync_health_label.setText(last_sync_text)
            return
        caught_up = self.strings.text("settings.sync_caught_up")
        self.sync_health_label.setText(f"{last_sync_text} · {caught_up}")

    def focus_sync_section(self) -> None:
        if self.network_screen is not None:
            self.ensureWidgetVisible(self.network_screen, 0, 24)
        self.ensureWidgetVisible(self.sync_heading, 0, 24)
        bar = self.verticalScrollBar()
        bar.setValue(min(bar.maximum(), self.sync_heading.y()))

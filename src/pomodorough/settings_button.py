from __future__ import annotations

import math

from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import QColor, QPainter, QPaintEvent, QPalette, QPen
from PySide6.QtWidgets import QStyleOptionToolButton, QToolButton

from .railway_palette import SIGNAL, STEEL, TICKET


class SettingsButton(QToolButton):
    """The header settings button; it carries a dot while sync needs the user."""

    def __init__(self) -> None:
        super().__init__()
        self._attention = False

    def attention(self) -> bool:
        return self._attention

    def set_attention(self, attention: bool, description: str = "") -> None:
        if attention == self._attention:
            return
        self._attention = attention
        self.setAccessibleDescription(description if attention else "")
        self.update()

    def _gear_ink(self, painter: QPainter) -> QColor:
        if self.isChecked():
            return QColor(TICKET if self.isEnabled() else STEEL)
        option = QStyleOptionToolButton()
        self.initStyleOption(option)
        return option.palette.color(QPalette.ColorRole.ButtonText)

    def paintEvent(self, event: QPaintEvent) -> None:
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        if self.icon().isNull() and not self.text():
            self._paint_gear(painter, self._gear_ink(painter))
        if not self._attention:
            return
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(SIGNAL))
        radius = min(self.width(), self.height()) / 8
        painter.drawEllipse(
            QPointF(self.width() - radius * 2, radius * 2), radius, radius
        )

    def _paint_gear(self, painter: QPainter, ink: QColor) -> None:
        side = min(self.width(), self.height())
        center = QPointF(self.width() / 2, self.height() / 2)
        outer = side * 0.25
        tooth = side * 0.34
        pen = QPen(ink, max(1.8, side * 0.065), Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawEllipse(center, outer, outer)
        painter.drawEllipse(center, outer * 0.42, outer * 0.42)
        for index in range(8):
            angle = index * math.pi / 4
            dx, dy = math.cos(angle), math.sin(angle)
            painter.drawLine(
                QPointF(center.x() + dx * outer, center.y() + dy * outer),
                QPointF(center.x() + dx * tooth, center.y() + dy * tooth),
            )

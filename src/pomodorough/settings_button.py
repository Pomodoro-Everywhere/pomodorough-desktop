from __future__ import annotations

from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import QColor, QPainter, QPaintEvent
from PySide6.QtWidgets import QToolButton

from .railway_palette import SIGNAL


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

    def paintEvent(self, event: QPaintEvent) -> None:
        super().paintEvent(event)
        if not self._attention:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(SIGNAL))
        radius = min(self.width(), self.height()) / 8
        painter.drawEllipse(
            QPointF(self.width() - radius * 2, radius * 2), radius, radius
        )

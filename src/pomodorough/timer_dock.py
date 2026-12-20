from __future__ import annotations

from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtGui import QResizeEvent
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QSizePolicy

from .ui_motion import reveal


class TimerDock(QFrame):
    """Active session controls for pages away from the main clock."""

    def __init__(self, open_timer: str) -> None:
        super().__init__()
        self.setObjectName("timerDock")
        self._open_timer = open_timer
        self._timer: dict[str, Any] = {}
        self.clock = QPushButton()
        self.clock.setToolTip(open_timer)
        self.title = QLabel()
        self.title.setTextFormat(Qt.TextFormat.PlainText)
        self.title.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.toggle = QPushButton()
        self.toggle.setObjectName("dockToggle")
        layout = QHBoxLayout(self)
        layout.addWidget(self.clock)
        layout.addWidget(self.title, 1)
        layout.addWidget(self.toggle)
        self.hide()

    def matches(self, timer: dict[str, Any]) -> bool:
        return self._timer == timer

    def update_timer(
        self, timer: dict[str, Any], digits: str, context: str, primary: QPushButton
    ) -> None:
        if context != self.title.accessibleName() or self.toggle.text() != primary.text():
            reveal(self)
        self._timer = timer.copy()
        self.clock.setText(digits)
        self.clock.setAccessibleName(f"{self._open_timer}, {digits}")
        self.title.setAccessibleName(context)
        self._fit_title()
        self.toggle.setText(primary.text())
        self.toggle.setEnabled(primary.isEnabled())

    def resizeEvent(self, event: QResizeEvent) -> None:
        super().resizeEvent(event)
        self._fit_title()

    def _fit_title(self) -> None:
        self.title.setText(self.title.fontMetrics().elidedText(
            self.title.accessibleName(), Qt.TextElideMode.ElideRight, self.title.contentsRect().width()
        ))

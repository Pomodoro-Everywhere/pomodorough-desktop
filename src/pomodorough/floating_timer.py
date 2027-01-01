from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QFont
from PySide6.QtWidgets import QDialog, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from .ui_motion import reveal


class FloatingTimer(QDialog):
    def __init__(self, parent: QWidget | None, title: str = "Pomodorough") -> None:
        super().__init__(parent, Qt.WindowType.Tool | Qt.WindowType.WindowStaysOnTopHint)
        self.setAttribute(Qt.WidgetAttribute.WA_QuitOnClose, False)
        self.setWindowTitle(title)
        layout = QVBoxLayout(self)
        self.digits = QLabel()
        font = self.digits.font()
        if font.pixelSize() > 0:
            font.setPixelSize(max(1, font.pixelSize() * 3))
        else:
            base_pt = font.pointSizeF() if font.pointSizeF() > 0 else 12.0
            font.setPointSizeF(max(1.0, base_pt * 3))
        font.setBold(True)
        font.setFeature(QFont.Tag("tnum"), 1)
        self.digits.setFont(font)
        self.digits.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.task = QLabel()
        self.task.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.task.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.digits)
        layout.addWidget(self.task)
        actions = QHBoxLayout()
        self.primary = QPushButton()
        self.finish = QPushButton()
        actions.addWidget(self.primary)
        actions.addWidget(self.finish)
        layout.addLayout(actions)

    def render(self, digits: str, title: str, primary: QPushButton, finish: QPushButton) -> None:
        self.digits.setText(digits)
        metrics = self.task.fontMetrics()
        width = self.digits.fontMetrics().horizontalAdvance("000:00")
        self.task.setText(metrics.elidedText(title, Qt.TextElideMode.ElideRight, width))
        self.task.setVisible(bool(title))
        if self.task.toolTip() != title:
            self.task.setToolTip(title)
            reveal(self.task)
        for target, source in ((self.primary, primary), (self.finish, finish)):
            changed = target.text() != source.text() or target.isHidden() != source.isHidden()
            target.setText(source.text())
            target.setEnabled(source.isEnabled())
            target.setVisible(not source.isHidden())
            if changed:
                reveal(target)

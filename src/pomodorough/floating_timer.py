from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget


class FloatingTimer(QDialog):
    def __init__(self, parent: QWidget) -> None:
        super().__init__(parent, Qt.WindowType.Tool | Qt.WindowType.WindowStaysOnTopHint)
        self.setWindowTitle("Pomodorough")
        layout = QVBoxLayout(self)
        self.digits = QLabel()
        font = self.digits.font()
        font.setPointSizeF(font.pointSizeF() * 3)
        font.setBold(True)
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
        self.task.setToolTip(title)
        self.task.setVisible(bool(title))
        for target, source in ((self.primary, primary), (self.finish, finish)):
            target.setText(source.text())
            target.setEnabled(source.isEnabled())
            target.setVisible(not source.isHidden())

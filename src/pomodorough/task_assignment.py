"""Choose where a task selection made during a focus should apply."""

from PySide6.QtCore import QSignalBlocker
from PySide6.QtWidgets import QLabel, QSizePolicy, QVBoxLayout, QWidget

from .eliding_combo import ElidingComboBox
from .localization import Strings


class TaskAssignment(QWidget):
    def __init__(self, strings: Strings) -> None:
        super().__init__()
        self.strings = strings
        self.combo = ElidingComboBox()
        self.combo.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.combo.setAccessibleName(strings.text("task.assignment"))
        self.combo.addItems([strings.text("task.switch"), strings.text("task.next")])
        self.explanation = QLabel()
        self.explanation.setWordWrap(True)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.combo)
        layout.addWidget(self.explanation)
        self.combo.currentIndexChanged.connect(self._explain)
        self._explain()
        self.hide()

    def next_only(self) -> bool:
        return self.combo.currentIndex() == 1

    def _explain(self) -> None:
        detail = self.strings.text("task.next_detail" if self.next_only() else "task.switch_detail")
        self.explanation.setText(detail)
        self.combo.setAccessibleDescription(detail)

    def show_for_focus(self, focus: bool) -> None:
        if not focus and self.next_only():
            with QSignalBlocker(self.combo):
                self.combo.setCurrentIndex(0)
            self._explain()
        self.setVisible(focus)

from PySide6.QtCore import Signal
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QLabel,
    QLineEdit,
    QVBoxLayout,
    QWidget,
)

from .localization import Strings


class TimerTaskDialog(QDialog):
    submitted = Signal(str)

    def __init__(self, strings: Strings, parent: QWidget) -> None:
        super().__init__(parent)
        self.setWindowTitle(strings.text("task.new"))
        layout = QVBoxLayout(self)
        self.title = QLineEdit()
        self.title.setAccessibleName(strings.text("task.name_accessible"))
        self.title.setPlaceholderText(strings.text("task.placeholder"))
        layout.addWidget(self.title)
        self.error = QLabel(strings.text("task.error.add_failed"))
        self.error.setWordWrap(True)
        self.error.hide()
        layout.addWidget(self.error)
        buttons = QDialogButtonBox()
        self.create = buttons.addButton(
            strings.text("task.create"), QDialogButtonBox.ButtonRole.AcceptRole
        )
        self.create.setDefault(True)
        self.create.setEnabled(False)
        buttons.addButton(strings.text("task.error.cancel"), QDialogButtonBox.ButtonRole.RejectRole)
        buttons.rejected.connect(self.reject)
        buttons.accepted.connect(lambda: self.submitted.emit(self.title.text()))
        self.title.textChanged.connect(self._draft_changed)
        self.finished.connect(self.title.clear)
        layout.addWidget(buttons)

    def _draft_changed(self, title: str) -> None:
        self.create.setEnabled(bool(title.strip()))
        self.error.hide()

    def show_failure(self) -> None:
        self.error.show()
        self.title.setFocus()

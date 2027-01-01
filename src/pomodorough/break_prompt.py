"""The break's own widgets: one suggestion under the dial and "Back to it?"."""

from __future__ import annotations

from PySide6.QtCore import QEvent, Qt, Signal
from PySide6.QtWidgets import QFrame, QLabel, QSizePolicy, QVBoxLayout, QWidget

from .localization import Strings
from .wrapping_push_button import WrappingPushButton


class BreakSuggestion(QLabel):
    """One large suggestion, the only thing under the dial during a break."""

    def __init__(self, strings: Strings, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.strings = strings
        self.setObjectName("breakSuggestion")
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.setWordWrap(True)
        self.hide()

    def show_suggestion(self, key: str | None) -> None:
        text = self.strings.text(f"break.suggestion.{key}") if key else ""
        if self.text() != text:
            self.setText(text)
        self.setVisible(bool(text))


class BackToItPrompt(QFrame):
    """Asks before the next focus once a break ends; never starts anything itself."""

    continue_requested = Signal()
    switch_requested = Signal()
    stop_requested = Signal()

    def __init__(self, strings: Strings, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.strings = strings
        self.setObjectName("backToIt")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        self.title = QLabel(strings.text("break.back_title"))
        self.title.setObjectName("backToItTitle")
        self.title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.title.setWordWrap(True)
        self.continue_button = WrappingPushButton(strings.text("break.continue"))
        self.continue_button.setObjectName("primaryButton")
        self.switch_button = WrappingPushButton(strings.text("break.switch_task"))
        self.stop_button = WrappingPushButton(strings.text("break.stop"))
        for widget in (self.title, self.continue_button, self.switch_button, self.stop_button):
            layout.addWidget(widget)
        self.continue_button.clicked.connect(self.continue_requested)
        self.switch_button.clicked.connect(self.switch_requested)
        self.stop_button.clicked.connect(self.stop_requested)
        self.hide()

    def resizeEvent(self, event: QEvent) -> None:
        super().resizeEvent(event)
        self._fit_buttons()

    def _fit_buttons(self) -> None:
        budget = max(0, self.contentsRect().width())
        if budget <= 0:
            return
        for button in (self.continue_button, self.switch_button, self.stop_button):
            button.set_width_budget(budget)

    def ask(self, task_title: str | None, enabled: bool) -> None:
        label = (
            self.strings.text("break.continue_task", task=task_title.replace("&", "&&"))
            if task_title
            else self.strings.text("break.continue")
        )
        if self.continue_button.text() != label:
            self.continue_button.setText(label)
        for button in (self.continue_button, self.switch_button, self.stop_button):
            button.setEnabled(enabled)
        self.show()
        self._fit_buttons()

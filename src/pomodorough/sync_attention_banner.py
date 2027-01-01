from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QAccessible, QAccessibleAnnouncementEvent
from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton

from .localization import Strings
from .sync_attention import SyncAttention


class SyncAttentionBanner(QFrame):
    """The one sync message, in the page flow below the top bar.

    It never floats over the dial or the task list. It holds one sentence
    and one action; the owner decides what the action does.
    """

    action_requested = Signal(object)

    def __init__(self, strings: Strings) -> None:
        super().__init__()
        self.strings = strings
        self.attention: SyncAttention | None = None
        self._detail = ""
        self.setObjectName("syncAttention")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        layout = QHBoxLayout(self)
        spacing = self.fontMetrics().averageCharWidth()
        layout.setContentsMargins(spacing * 2, spacing, spacing * 2, spacing)
        layout.setSpacing(spacing * 2)
        self.label = QLabel()
        self.label.setObjectName("syncAttentionLabel")
        self.label.setWordWrap(True)
        self.action_button = QPushButton()
        self.action_button.setObjectName("syncAttentionAction")
        self.action_button.clicked.connect(self._act)
        layout.addWidget(self.label, 1)
        layout.addWidget(self.action_button)
        self.setVisible(False)

    def present(self, attention: SyncAttention | None, detail: str = "") -> None:
        """Show the sentence and action for one case, or hide for None."""
        if (attention, detail) == (self.attention, self._detail):
            return
        self.attention = attention
        self._detail = detail
        if attention is None:
            self.setVisible(False)
            return
        sentence = self.strings.text(
            f"sync.attention.{attention.value}", detail=detail
        )
        self.label.setText(sentence)
        self.action_button.setText(
            self.strings.text(f"sync.attention.{attention.value}_action")
        )
        self.setAccessibleName(sentence)
        self.setVisible(True)
        # A screen reader would not read a banner that appears on its own.
        QAccessible.updateAccessibility(QAccessibleAnnouncementEvent(self, sentence))

    def _act(self) -> None:
        if self.attention is not None:
            self.action_requested.emit(self.attention)

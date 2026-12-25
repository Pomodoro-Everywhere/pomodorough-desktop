"""Mountains view placeholder for Step 5; full Core landscape arrives in Step 6."""

from __future__ import annotations

from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QLabel, QVBoxLayout, QWidget

from .localization import Strings


class MountainsScreen(QWidget):
    """History landscape view (populated in Step 6 via history.landscape.v1)."""

    def __init__(self, strings: Strings, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.strings = strings
        self.setObjectName("mountainsScreen")
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        layout = QVBoxLayout(self)
        self.title = QLabel(strings.text("mountains.title"))
        self.title.setObjectName("sectionTitle")
        layout.addWidget(self.title)
        layout.addStretch(1)

    def render(
        self,
        history: list[dict[str, Any]],
        known_tasks: dict[str, dict[str, Any]],
    ) -> None:
        del history, known_tasks

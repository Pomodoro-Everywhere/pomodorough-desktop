"""Typed-start input field and global Ctrl/Cmd+K quick-start dialog."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from PySide6.QtCore import QEvent, Qt, Signal
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from .localization import Strings
from .shared_core import StartParseResult


class TypedStartField(QWidget):
    """Single-line typed start input with live Core preview and match picks."""

    submitted = Signal(str)
    cancelled = Signal()

    def __init__(
        self,
        strings: Strings,
        parse_callback: Callable[[str], tuple[StartParseResult | None, str, dict[str, str]]],
        parent: QWidget | None = None,
        *,
        show_close_button: bool = False,
    ) -> None:
        super().__init__(parent)
        self.strings = strings
        self._parse = parse_callback
        self._last_result: StartParseResult | None = None
        self.close_button: QPushButton | None = None
        self.setObjectName("typedStartField")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(4)
        outer.addLayout(self._build_bar(strings, show_close_button))
        self.matches_list = QListWidget()
        self.matches_list.setObjectName("typedStartMatches")
        self.matches_list.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.matches_list.itemClicked.connect(self._choose_match)
        self.matches_list.hide()
        outer.addWidget(self.matches_list)

    def _build_bar(self, strings: Strings, show_close_button: bool) -> QHBoxLayout:
        bar = QHBoxLayout()
        bar.setContentsMargins(12, 6, 12, 6)
        bar.setSpacing(8)
        self.input = QLineEdit()
        self.input.setObjectName("typedStartInput")
        self.input.setPlaceholderText(strings.text("typed_start.placeholder"))
        self.input.setAccessibleName(strings.text("typed_start.accessible_name"))
        self.input.setClearButtonEnabled(True)
        self.input.textChanged.connect(self._on_text_changed)
        self.input.returnPressed.connect(self._submit)
        self.input.installEventFilter(self)
        self.preview = QLabel()
        self.preview.setObjectName("typedStartPreview")
        self.preview.setTextFormat(Qt.TextFormat.PlainText)
        self.preview.hide()
        bar.addWidget(self.input, 1)
        bar.addWidget(self.preview)
        if show_close_button:
            self.close_button = QPushButton("×")
            self.close_button.setObjectName("typedStartClose")
            label = strings.text("dialog.cancel")
            self.close_button.setAccessibleName(label)
            self.close_button.setToolTip(label)
            self.close_button.clicked.connect(self.cancelled.emit)
            bar.addWidget(self.close_button)
        return bar

    @property
    def last_result(self) -> StartParseResult | None:
        return self._last_result

    def text(self) -> str:
        return self.input.text()

    def set_text(self, value: str) -> None:
        self.input.setText(value)

    def clear_input(self) -> None:
        self.input.clear()
        self.preview.clear()
        self.preview.hide()
        self.matches_list.clear()
        self.matches_list.hide()
        self._last_result = None

    def refresh_preview(self) -> None:
        self._on_text_changed(self.input.text())

    def _on_text_changed(self, text: str) -> None:
        if not text.strip():
            self._last_result = None
            self.preview.clear()
            self.preview.hide()
            self.matches_list.clear()
            self.matches_list.hide()
            return
        result, preview_text, titles = self._parse(text)
        self._last_result = result
        self.preview.setText(preview_text)
        self.preview.setVisible(bool(preview_text))
        self._populate_matches(result, titles)

    def _populate_matches(
        self, result: StartParseResult | None, titles: dict[str, str]
    ) -> None:
        self.matches_list.clear()
        matches = result.matches if result is not None else []
        if len(matches) < 2:
            self.matches_list.hide()
            return
        for task_id in matches:
            title = titles.get(task_id)
            if not title:
                continue
            item = QListWidgetItem(title)
            item.setData(Qt.ItemDataRole.UserRole, title)
            self.matches_list.addItem(item)
        if self.matches_list.count() > 0:
            row_h = max(1, self.matches_list.sizeHintForRow(0))
            visible = min(5, self.matches_list.count())
            self.matches_list.setMaximumHeight(row_h * visible + 8)
            self.matches_list.show()
        else:
            self.matches_list.hide()

    def _choose_match(self, item: QListWidgetItem) -> None:
        title = item.data(Qt.ItemDataRole.UserRole)
        if isinstance(title, str) and title:
            self.input.setText(title)
            self.matches_list.hide()
            self.input.setFocus()

    def _submit(self) -> None:
        current = self.matches_list.currentItem()
        if self.matches_list.isVisible() and current is not None:
            self._choose_match(current)
            return
        text = self.input.text()
        if text.strip():
            self.submitted.emit(text)

    def eventFilter(self, watched: Any, event: QEvent) -> bool:
        if watched is self.input and event.type() == QEvent.Type.KeyPress:
            assert isinstance(event, QKeyEvent)
            if self._handle_navigation_key(event):
                return True
        return super().eventFilter(watched, event)

    def _handle_navigation_key(self, event: QKeyEvent) -> bool:
        key = event.key()
        if key == Qt.Key.Key_Escape:
            if self.matches_list.isVisible():
                self.matches_list.hide()
            else:
                self.cancelled.emit()
            return True
        if not self.matches_list.isVisible() or self.matches_list.count() == 0:
            return False
        if key == Qt.Key.Key_Down:
            row = (self.matches_list.currentRow() + 1) % self.matches_list.count()
            self.matches_list.setCurrentRow(row)
            return True
        if key == Qt.Key.Key_Up:
            row = (self.matches_list.currentRow() - 1) % self.matches_list.count()
            self.matches_list.setCurrentRow(row)
            return True
        return False


class TypedStartDialog(QDialog):
    """Global Ctrl/Cmd+K typed-start field reachable from any screen."""

    def __init__(
        self,
        strings: Strings,
        parse_callback: Callable[[str], tuple[StartParseResult | None, str, dict[str, str]]],
        execute_callback: Callable[[str], bool],
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._execute = execute_callback
        self.setWindowTitle(strings.text("typed_start.dialog_title"))
        layout = QVBoxLayout(self)
        self.field = TypedStartField(strings, parse_callback, self)
        self.field.submitted.connect(self._on_submit)
        self.field.cancelled.connect(self.reject)
        layout.addWidget(self.field)
        self._update_minimum_width()

    def _update_minimum_width(self) -> None:
        char_w = max(1, self.fontMetrics().averageCharWidth())
        placeholder_w = self.field.input.fontMetrics().horizontalAdvance(
            self.field.input.placeholderText()
        )
        preferred = max(char_w * 52, placeholder_w + char_w * 14)
        screen = self.screen()
        if screen is None and self.parentWidget() is not None:
            screen = self.parentWidget().screen()
        if screen is None:
            screen = QApplication.primaryScreen()
        avail_w = screen.availableGeometry().width() if screen is not None else 0
        if avail_w > 0:
            max_w = min(avail_w, max(char_w * 20, avail_w - char_w * 4))
            target = min(preferred, max_w)
        else:
            target = preferred
        self.setMinimumWidth(target)

    def open_prompt(self) -> None:
        self.field.clear_input()
        self._update_minimum_width()
        self.adjustSize()
        self.show()
        self.raise_()
        self.activateWindow()
        self.field.input.setFocus()

    def _on_submit(self, text: str) -> None:
        if self._execute(text):
            self.field.clear_input()
            self.accept()

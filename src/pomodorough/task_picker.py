"""Focus task combo that keeps the start of a long title readable.

DSK-06: a task title can be much wider than the Timer screen gives the
picker. The closed picker shows the start of the title and ends it with an
ellipsis, the popup elides the same way, and the tooltip names the whole
title. The retarget hint stays in the accessible description and follows the
title in the tooltip.
"""

from __future__ import annotations

from PySide6.QtCore import QEvent, QRect, QSize, Qt
from PySide6.QtWidgets import QComboBox, QStyleOptionComboBox

from .eliding_combo import ElidingComboBox

# Widths in characters of the font, so they grow with the font size. The
# picker asks for room for the preferred count and no more, so a long title
# never widens the Timer screen; a narrow window may squeeze it to the least
# count, which still shows the start of a title before the ellipsis.
_LEAST_CHARACTERS = 4
_PREFERRED_CHARACTERS = 20
_METRIC_RESET_EVENTS = frozenset(
    {
        QEvent.Type.FontChange,
        QEvent.Type.ApplicationFontChange,
        QEvent.Type.StyleChange,
        QEvent.Type.Polish,
        QEvent.Type.LayoutDirectionChange,
    }
)


class TaskPicker(ElidingComboBox):
    def __init__(self) -> None:
        super().__init__()
        self._hint = ""
        self._cached_font = self.font()
        self._x_advance_cache: int | None = None
        self._frame_width_cache: int | None = None
        self._title_width_cache: dict[str, int] = {}
        self.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.setMinimumContentsLength(_LEAST_CHARACTERS)
        self.currentIndexChanged.connect(self._refresh_tool_tip)

    def _invalidate_metric_caches(self) -> None:
        self._cached_font = self.font()
        self._x_advance_cache = None
        self._frame_width_cache = None
        self._title_width_cache.clear()

    def _sync_metric_caches(self) -> None:
        if self.font() != self._cached_font:
            self._invalidate_metric_caches()

    def event(self, event: QEvent) -> bool:
        handled = super().event(event)
        if event.type() in _METRIC_RESET_EVENTS:
            self._invalidate_metric_caches()
        return handled

    def set_hint(self, hint: str) -> None:
        self._hint = hint
        self.setAccessibleDescription(hint)
        self._refresh_tool_tip()

    def add_choice(self, title: str, task_id: str | None) -> None:
        self.addItem(title, task_id)
        if task_id is not None:
            self.setItemData(self.count() - 1, title, Qt.ItemDataRole.ToolTipRole)

    def _refresh_tool_tip(self) -> None:
        if self.currentData() is None:
            self.setToolTip(self._hint)
            return
        title = self.currentText()
        self.setToolTip(f"{title}\n{self._hint}" if self._hint else title)

    def sizeHint(self) -> QSize:
        self._sync_metric_caches()
        hint = super().sizeHint()
        if self._x_advance_cache is None:
            self._x_advance_cache = self.fontMetrics().horizontalAdvance("X")
        # QComboBox measures its minimum contents length in "X" advances.
        extra = self._x_advance_cache * (_PREFERRED_CHARACTERS - _LEAST_CHARACTERS)
        return QSize(hint.width() + extra, hint.height())

    def _title_width(self, title: str) -> int:
        self._sync_metric_caches()
        cached = self._title_width_cache.get(title)
        if cached is not None:
            return cached
        width = self.fontMetrics().horizontalAdvance(title)
        self._title_width_cache[title] = width
        return width

    def _frame_width(self) -> int:
        self._sync_metric_caches()
        if self._frame_width_cache is not None:
            return self._frame_width_cache
        option = QStyleOptionComboBox()
        self.initStyleOption(option)
        hint = self.sizeHint()
        option.rect = QRect(0, 0, hint.width(), hint.height())
        self._frame_width_cache = hint.width() - self.text_field(option).width()
        return self._frame_width_cache

    def shows_whole(self, title: str, width: int) -> bool:
        """Whether a picker this wide shows the title without an ellipsis."""
        return self._title_width(title) <= width - self._frame_width()

    def least_width_showing(self, title: str) -> int:
        """Least picker width that shows the title without an ellipsis.

        The style takes the frame and the arrow from the picker's width at
        a fixed amount, so the field is that much narrower at any width.
        """
        return self._title_width(title) + self._frame_width()

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from PySide6.QtCore import QDateTime, QEvent, QLocale, QObject, QPoint, QRect, QSize, Qt, Signal
from PySide6.QtGui import QKeyEvent, QPalette, QResizeEvent
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QFrame,
    QLabel,
    QListView,
    QListWidget,
    QListWidgetItem,
    QScrollArea,
    QStyledItemDelegate,
    QVBoxLayout,
    QWidget,
)

from .ui_motion import reveal
from .arrival_minutes_wording import arrival_minutes
from .core import TERMINAL_STATUSES, _local_tz_signature
from .history_timetable import HistoryTimetable, Session, focus_totals
from .wrapping_push_button import WrappingPushButton
from .localization import Strings
from .railway_palette import (
    PLATFORM,
    PLATFORM_DEEP,
    PORCELAIN,
    STEEL,
    TRACK,
    control_border,
    signal_accent,
)
from .reflow_row import ReflowRow

_DOWNWARD_KEYS = (Qt.Key.Key_Down, Qt.Key.Key_PageDown)
_UPWARD_KEYS = (Qt.Key.Key_Up, Qt.Key.Key_PageUp)
_PAGE_KEYS = (Qt.Key.Key_PageDown, Qt.Key.Key_PageUp)


# Three arrivals of two text lines each.
_PREFERRED_TEXT_LINES = 6
_CACHE_RESET_EVENTS = frozenset(
    {
        QEvent.Type.FontChange,
        QEvent.Type.ApplicationFontChange,
        QEvent.Type.StyleChange,
        QEvent.Type.Polish,
        QEvent.Type.LayoutDirectionChange,
        QEvent.Type.PaletteChange,
    }
)
_SIZE_HINT_CACHE_LIMIT = 512


class _ArrivalItemDelegate(QStyledItemDelegate):
    """Cache item size hints across QListView's repeated moveCursor probes."""

    def __init__(self, parent: QListWidget) -> None:
        super().__init__(parent)
        self._cache: dict[tuple[Any, ...], QSize] = {}

    def invalidate(self) -> None:
        self._cache.clear()

    def sizeHint(self, option: Any, index: Any) -> QSize:
        if (
            index.data(Qt.ItemDataRole.SizeHintRole) is not None
            or index.data(Qt.ItemDataRole.DecorationRole) is not None
        ):
            return super().sizeHint(option, index)
        widget = option.widget
        viewport_width = widget.viewport().width() if widget is not None else -1
        font_override = index.data(Qt.ItemDataRole.FontRole)
        key = (
            index.data(Qt.ItemDataRole.DisplayRole),
            option.font.key(),
            font_override.key() if hasattr(font_override, "key") else font_override,
            option.rect.width(),
            viewport_width,
            option.direction,
            option.features.value,
            index.data(Qt.ItemDataRole.TextAlignmentRole),
        )
        cached = self._cache.get(key)
        if cached is not None:
            return QSize(cached)
        hint = super().sizeHint(option, index)
        if len(self._cache) >= _SIZE_HINT_CACHE_LIMIT:
            self._cache.clear()
        self._cache[key] = QSize(hint)
        return hint


@dataclass(frozen=True, slots=True)
class CutStep:
    """A step through a tall row that the row's edge cut short."""

    row: int
    rect: QRect
    step: int
    start: int


@dataclass(frozen=True, slots=True)
class PagedStep:
    """A page between rows: its key, and the positions it left and reached."""

    key: int
    start: tuple[int, int]
    landed: tuple[int, int]


@dataclass(frozen=True, slots=True)
class ReadingAnchor:
    """Where the current row's top edge sat in the viewport, and at which sizes."""

    top: int
    line_spacing: int
    row_height: int
    view_height: int


@dataclass(frozen=True, slots=True)
class HeldAnchor:
    """A font change's reading anchor and the position applying it left."""

    anchor: ReadingAnchor
    position: tuple[int, int]


class ArrivalsList(QListWidget):
    """Arrival list whose keyboard paths read rows taller than the viewport.

    R54-D02: Qt row navigation jumps from one row edge to the next, so a
    focused keyboard user could never see the hidden part of a tall row.
    Up/Down scroll one text line and PageUp/PageDown one viewport through the
    current row before moving to its neighbor, and the reverse key retraces
    each step; Home/End reach the scroll limits at the boundary rows. Paging
    never skips content, a page between rows and its reverse return to the
    same row, and the current row keeps its reading position when the font
    or the rows above change, also while the window reflows for a new font.
    """

    def __init__(self) -> None:
        super().__init__()
        self._item_delegate = _ArrivalItemDelegate(self)
        self.setItemDelegate(self._item_delegate)
        self._line_spacing = self.fontMetrics().lineSpacing()
        self._cut_step: CutStep | None = None
        self._paged_step: PagedStep | None = None
        self._held_anchor: HeldAnchor | None = None

    def event(self, event: QEvent) -> bool:
        if event.type() in _CACHE_RESET_EVENTS:
            self._item_delegate.invalidate()
        return super().event(event)

    def clear(self) -> None:
        self._item_delegate.invalidate()
        super().clear()

    def sizeHint(self) -> QSize:
        # DSK-13: the page scrolls once the list would get less than this
        # height. Qt's stock hint is a fixed height, which made the page
        # scroll at the default font; three two-line arrivals follow the font.
        hint = super().sizeHint()
        lines = _PREFERRED_TEXT_LINES * self.fontMetrics().lineSpacing()
        height = max(self.minimumSizeHint().height(), lines + 2 * self.frameWidth())
        return QSize(hint.width(), height)

    def doItemsLayout(self) -> None:
        # A new layout moves the rows, so a remembered page no longer holds.
        self._paged_step = None
        # A new font reaches the widget before its rows are laid out again,
        # so their positions still match what the user was reading.
        spacing = self.fontMetrics().lineSpacing()
        if spacing != self._line_spacing:
            self._hold_reading_anchor()
        anchor = self._held_reading_anchor()
        super().doItemsLayout()
        self._line_spacing = spacing
        self._apply_held_anchor(anchor)

    def resizeEvent(self, event: QResizeEvent) -> None:
        # The window reflows after a font change and resizes the viewport.
        # The held anchor is checked before Qt clamps the scroll value to the
        # new range, then keeps the current row where the new font put it.
        anchor = self._held_reading_anchor()
        super().resizeEvent(event)
        self._apply_held_anchor(anchor)

    def _hold_reading_anchor(self) -> None:
        # An anchor still held from an earlier font change is kept, so a
        # font change and its reverse return the row to where it was.
        if self._held_reading_anchor() is not None:
            return
        anchor = self.reading_anchor()
        # Reading the anchor runs a pending layout, which may hold one first.
        if anchor is not None and self._held_anchor is None:
            self._held_anchor = HeldAnchor(anchor, self._position())

    def _held_reading_anchor(self) -> ReadingAnchor | None:
        # The anchor holds only while nothing else has moved the view or
        # changed the current row since it was applied.
        held = self._held_anchor
        if held is not None and held.position == self._position():
            return held.anchor
        self._held_anchor = None
        return None

    def _apply_held_anchor(self, anchor: ReadingAnchor | None) -> None:
        if anchor is None:
            return
        self.restore_reading_anchor(anchor)
        self._held_anchor = HeldAnchor(anchor, self._position())

    def reading_anchor(self) -> ReadingAnchor | None:
        """Return the current row's position, or None when it is off-screen."""
        item = self.currentItem()
        if item is None:
            return None
        rect = self.visualItemRect(item)
        if not rect.intersects(self.viewport().rect()):
            return None
        return ReadingAnchor(
            rect.top(), self._line_spacing, rect.height(), self.viewport().height()
        )

    def restore_reading_anchor(self, anchor: ReadingAnchor) -> bool:
        item = self.currentItem()
        if item is None:
            return False
        rect = self.visualItemRect(item)
        height = self.viewport().height()
        sizes = (self._line_spacing, rect.height(), height)
        if sizes == (anchor.line_spacing, anchor.row_height, anchor.view_height):
            # Nothing the reader sees changed size, so the view stays exactly
            # put, also where that leaves the current row partly hidden.
            return self._scroll_by(rect.top() - anchor.top)
        top = anchor.top
        if top < 0:
            # The text already read above the viewport scales with the font.
            top = -(-top * self._line_spacing // anchor.line_spacing)
        spare = height - rect.height()
        if spare >= 0:
            # A short row stays whole.
            top = max(0, min(top, spare))
        else:
            # A tall row keeps its top while that stays in view, as a smaller
            # viewport may not allow, and still fills the view to its bottom.
            top = max(spare, top if top < height else 0)
        return self._scroll_by(rect.top() - top)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        key = event.key()
        if self._scroll_within_current_row(key):
            self._paged_step = None
            event.accept()
            return
        self._cut_step = None
        if self._retrace_page(key):
            event.accept()
            return
        before = self._position()
        super().keyPressEvent(event)
        settled = self._settle_navigation(key, before[0])
        if self._page_stalled(key, before):
            settled = self._page_viewport(key, before)
        if key in _PAGE_KEYS and self._position() != before:
            self._paged_step = PagedStep(key, before, self._position())
        if settled:
            event.accept()

    def _retrace_page(self, key: int) -> bool:
        # Qt pages short rows by a count of rows and stops short beside a
        # tall row or a list end. The reverse page then moves the full count
        # and lands on another row than the page left. The reverse of the
        # page just made returns to where that page began instead; any other
        # key, a moved view or a new layout forgets the page.
        paged, self._paged_step = self._paged_step, None
        if paged is None or key not in _PAGE_KEYS or key == paged.key:
            return False
        if self._position() != paged.landed:
            return False
        row, value = paged.start
        self.verticalScrollBar().setValue(value)
        self._set_current_keeping_view(row)
        self._paged_step = PagedStep(key, paged.landed, paged.start)
        return True

    def _scroll_within_current_row(self, key: int) -> bool:
        rect = self._tall_current_rect()
        if rect is None or key not in (*_DOWNWARD_KEYS, *_UPWARD_KEYS):
            return False
        height = self.viewport().height()
        # Steps never exceed the viewport, so consecutive views leave no gap.
        step = height if key in _PAGE_KEYS else min(self._line_spacing, height)
        offset, last = -rect.top(), rect.height() - height
        if key in _DOWNWARD_KEYS:
            if offset >= last:
                return False
            return self._step_within(rect, step, min(offset + step, last))
        if offset <= 0:
            return False
        return self._step_within(rect, step, max(offset - step, 0))

    def _step_within(self, rect: QRect, step: int, stop: int) -> bool:
        # Steps are relative, so a step and its reverse retrace each other,
        # even from a wheel position. A step that the row's edge cut short is
        # remembered, so the reverse step returns to where it began rather
        # than a whole step past it.
        row, offset, cut = self.currentRow(), -rect.top(), self._cut_step
        self._cut_step = None
        if cut is not None and (cut.row, cut.rect, cut.step) == (row, rect, step):
            stop = cut.start
        elif abs(stop - offset) < step:
            landed = rect.translated(0, offset - stop)
            self._cut_step = CutStep(row, landed, step, offset)
        return self._scroll_by(stop - offset)

    def _settle_navigation(self, key: int, previous_row: int) -> bool:
        row = self.currentRow()
        if row < 0:
            return False
        if key in (Qt.Key.Key_Home, Qt.Key.Key_End):
            return self._reach_scroll_limit(key, row)
        if key in _UPWARD_KEYS and row != previous_row:
            return self._show_current_row_bottom()
        return False

    def _page_stalled(self, key: int, before: tuple[int, int]) -> bool:
        # Qt paging can move neither the current row nor the view beside a
        # row taller than the viewport, and in some small lists of short rows.
        if key not in _PAGE_KEYS or self.count() == 0:
            return False
        return self._position() == before

    def _page_viewport(self, key: int, before: tuple[int, int]) -> bool:
        if not self._enter_edge_row(key):
            height = self.viewport().height()
            self._scroll_by(height if key == Qt.Key.Key_PageDown else -height)
            self._set_current_keeping_view(self._paged_row(key))
        return self._position() != before

    def _enter_edge_row(self, key: int) -> bool:
        # A tall row partly shown at the edge is entered at its near end, as
        # Down and Up enter it, so paging back through it retraces the steps.
        height = self.viewport().height()
        row = self._edge_row(key)
        rect = self.visualItemRect(self.item(row))
        # A viewport-tall row shows whole on one page, so it has no near end
        # to enter first and pages like a short row.
        if rect.height() <= height:
            return False
        if key == Qt.Key.Key_PageDown and rect.top() > 0:
            self._scroll_by(rect.top())
        elif key == Qt.Key.Key_PageUp and rect.bottom() < height - 1:
            self._scroll_by(rect.bottom() + 1 - height)
        else:
            return False
        self._set_current_keeping_view(row)
        return True

    def _edge_row(self, key: int) -> int:
        """Return the row at the viewport edge that paging moves toward."""
        viewport = self.viewport().rect()
        forward = key == Qt.Key.Key_PageDown
        y = viewport.bottom() if forward else viewport.top()
        index = self.indexAt(QPoint(viewport.center().x(), y))
        if index.isValid():
            return index.row()
        return self.count() - 1 if forward else 0

    def _paged_row(self, key: int) -> int:
        # The edge row of the new page becomes current. When the page cuts it,
        # its inner neighbor is shown whole instead by pulling the page back
        # toward the previous one, which skips nothing.
        forward = key == Qt.Key.Key_PageDown
        row = self._edge_row(key)
        inner = row - 1 if forward else row + 1
        if not self._cut_by_page(row, forward) or not 0 <= inner < self.count():
            return row
        height = self.viewport().height()
        rect = self.visualItemRect(self.item(inner))
        # A viewport-tall inner row still fits the page, so the page is pulled
        # back to show it whole. Only a taller one cannot be shown whole.
        if rect.height() > height:
            return row
        if forward:
            self._scroll_by(min(rect.top(), 0))
        else:
            self._scroll_by(max(rect.bottom() + 1 - height, 0))
        return inner

    def _cut_by_page(self, row: int, forward: bool) -> bool:
        rect = self.visualItemRect(self.item(row))
        height = self.viewport().height()
        # A viewport-tall row fits the page exactly, so like a short row it is
        # cut only when an edge lies outside the page.
        if rect.height() <= height:
            return rect.top() < 0 or rect.bottom() >= height
        # A tall row is entered only at its near end. When that end lies
        # inside the page, the next page enters the row there instead.
        return rect.top() > 0 if forward else rect.bottom() < height - 1

    def _set_current_keeping_view(self, row: int) -> None:
        # Qt scrolls a new current row to its own edge; keep the page where
        # paging put it so consecutive pages stay contiguous.
        bar = self.verticalScrollBar()
        value = bar.value()
        self.setCurrentRow(row)
        bar.setValue(value)

    def _reach_scroll_limit(self, key: int, row: int) -> bool:
        bar = self.verticalScrollBar()
        if key == Qt.Key.Key_End and row == self.count() - 1:
            return self._scroll_by(bar.maximum() - bar.value())
        if key == Qt.Key.Key_Home and row == 0:
            return self._scroll_by(bar.minimum() - bar.value())
        return False

    def _show_current_row_bottom(self) -> bool:
        # Entering a tall row from below starts at its bottom so upward
        # reading continues through it instead of skipping to its top.
        rect = self._tall_current_rect()
        if rect is None:
            return False
        return self._scroll_by(rect.bottom() - self.viewport().height() + 1)

    def _tall_current_rect(self) -> QRect | None:
        item = self.currentItem()
        if item is None:
            return None
        rect = self.visualItemRect(item)
        viewport = self.viewport().rect()
        # A row exactly as tall as the viewport counts as tall, so the keys
        # also read the part of it that a viewport edge cuts off.
        if rect.height() < viewport.height() or not rect.intersects(viewport):
            return None
        return rect

    def _position(self) -> tuple[int, int]:
        return self.currentRow(), self.verticalScrollBar().value()

    def _scroll_by(self, delta: int) -> bool:
        bar = self.verticalScrollBar()
        before = bar.value()
        bar.setValue(before + delta)
        return bar.value() != before


class ArrivalsScreen(QFrame):
    repeat_requested = Signal(object)

    def __init__(self, strings: Strings, device_id: str) -> None:
        super().__init__()
        self._render_signature: tuple[Any, ...] | None = None
        self._time_label_cache: dict[tuple[str, tuple[Any, ...]], str] = {}
        self.strings = strings
        self.setObjectName("ticket")
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        # DSK-13: large fonts in a small window outgrow the page, so the page
        # scrolls instead of clipping the subtitle and crushing the list. The
        # scroll area is no Tab stop; the list inside it takes focus.
        self._scroll = QScrollArea(self)
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        outer.addWidget(self._scroll, 1)
        self._content = QWidget(self._scroll)
        layout = QVBoxLayout(self._content)
        layout.setContentsMargins(18, 16, 18, 18)
        layout.setSpacing(10)
        layout.addLayout(self._build_header())
        self._build_body(layout, device_id)
        self._scroll.setWidget(self._content)
        # DSK-13: the header reflows when the page width, the font or the
        # count changes. The page's own events cover the font and the count.
        # They do not cover every width: once the viewport is narrower than
        # the page's minimum width, the scroll area keeps the page at that
        # width and the page gets no resize. The viewport's events do.
        self._scroll.viewport().installEventFilter(self)
        self._content.installEventFilter(self)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if event.type() in (QEvent.Type.Resize, QEvent.Type.LayoutRequest):
            self._reflow_header()
        return super().eventFilter(watched, event)

    def _reflow_header(self) -> None:
        margins = self._content.layout().contentsMargins()
        width = self._scroll.viewport().width() - margins.left() - margins.right()
        self._header.fit(width)
        self.show_timetable.set_width_budget(width)
        self.repeat_button.set_width_budget(width)
        self._footer.fit(width)

    def _build_header(self) -> ReflowRow:
        # DSK-13: at large fonts the title and the count badge are wider than
        # the page together. The badge then moves under the heading, so the
        # page never has to scroll sideways to show it. The sideways bar
        # stays as needed for a title that is wider than the page by itself.
        header = self._header = ReflowRow()
        heading = QVBoxLayout()
        title = QLabel(self.strings.text("arrivals.title"))
        title.setObjectName("sectionTitle")
        self.history_scope = QLabel(self.strings.plural("history.today", 0, minutes=0))
        self.history_scope.setObjectName("taskSubtitle")
        self.history_scope.setWordWrap(True)
        self.sync_hint = QLabel(self.strings.text("arrivals.sync_hint"))
        self.sync_hint.setObjectName("taskSubtitle")
        self.sync_hint.setWordWrap(True)
        self.sync_hint.hide()
        heading.addWidget(title)
        heading.addWidget(self.history_scope)
        heading.addWidget(self.sync_hint)
        self.history_count = QLabel("0")
        self.history_count.setObjectName("countBadge")
        header.addLayout(heading)
        header.addStretch()
        # Leading: a stacked badge keeps its own width instead of the page's.
        header.addWidget(self.history_count, 0, Qt.AlignmentFlag.AlignLeading)
        return header

    def _build_body(self, layout: QVBoxLayout, device_id: str) -> None:
        self.history_list = ArrivalsList()
        self.history_list.setAccessibleName(self.strings.text("arrivals.accessible"))
        self.history_list.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.history_list.setVerticalScrollMode(
            QAbstractItemView.ScrollMode.ScrollPerPixel
        )
        # DSK-09: rows wrap at word boundaries to the list width, so status
        # and duration never hide behind a horizontal scroll bar. Only a
        # single word wider than the list still needs the bar; it stays as
        # needed so that word is never cut off.
        self.history_list.setWordWrap(True)
        self.history_list.setResizeMode(QListView.ResizeMode.Adjust)
        self.history_list.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        layout.addWidget(self.history_list, 1)
        self.device_label = QLabel(
            self.strings.text("device.label", device=device_id[-8:].upper())
        )
        self.device_label.setObjectName("device")
        self._build_history_actions(layout)

    def _build_history_actions(self, layout: QVBoxLayout) -> None:
        self._retained: list[dict[str, Any]] = []
        self._known_tasks: dict[str, Any] = {}
        self.timetable = HistoryTimetable(self.strings, self)
        self.timetable.repeat.connect(self.repeat_requested.emit)
        self.show_timetable = WrappingPushButton(self.strings.text("history.timetable"))
        self.show_timetable.clicked.connect(self._open_timetable)
        self.repeat_button = WrappingPushButton(self.strings.text("history.repeat"))
        self.repeat_button.setEnabled(False)
        self.repeat_button.clicked.connect(self._repeat_current)
        self.history_list.currentRowChanged.connect(self._enable_repeat)
        self.device_label.setWordWrap(True)
        footer = self._footer = ReflowRow()
        footer.addWidget(self.show_timetable)
        footer.addWidget(self.repeat_button)
        footer.addWidget(self.device_label)
        layout.addLayout(footer)

    def _enable_repeat(self, index: int) -> None:
        self.repeat_button.setEnabled(0 <= index < len(self._retained))

    def _repeat_current(self) -> None:
        index = self.history_list.currentRow()
        if 0 <= index < len(self._retained):
            self.repeat_requested.emit(self._retained[index])

    def _open_timetable(self) -> None:
        self.timetable.show_history(self._retained, self._known_tasks)
        self.timetable.show()
        self.timetable.raise_()

    def render(
        self,
        history: list[dict[str, Any]],
        known_tasks: dict[str, dict[str, Any]],
        *,
        sync_route_active: bool = True,
    ) -> None:
        retained = [item for item in history if item.get("status") in TERMINAL_STATUSES]
        # Without a signed-in account or an Iroh room every arrival stays
        # "Pending sync", so the header says what starts the sync.
        show_hint = not sync_route_active and any(
            item.get("pending") for item in retained
        )
        if show_hint != (not self.sync_hint.isHidden()):
            self.sync_hint.setVisible(show_hint)
        signature = (date.today(), self._signature(retained, known_tasks))
        if signature == self._render_signature:
            return
        self._render_signature = signature
        self._retained = retained
        self._known_tasks = known_tasks
        if self.timetable.isVisible():
            self.timetable.show_history(retained, known_tasks)
        self._render_header(retained)
        current_id = self._current_arrival_id()
        scroll = self._scroll_position()
        anchor = self.history_list.reading_anchor()
        locale = QLocale()
        date_format = locale.dateTimeFormat(QLocale.FormatType.ShortFormat)
        locale_key = (locale.name(), date_format, _local_tz_signature())
        self.history_list.setUpdatesEnabled(False)
        try:
            self.history_list.clear()
            # Med: show every retained arrival; the list scrolls instead of
            # hard-truncating at 8 rows.
            for item in retained:
                self._render_item(
                    item,
                    known_tasks,
                    locale=locale,
                    date_format=date_format,
                    locale_key=locale_key,
                )
            if not retained:
                self._render_empty()
        finally:
            self.history_list.setUpdatesEnabled(True)
        self._restore_arrival(current_id, scroll, anchor)
        reveal(self.history_list)

    def _signature(
        self,
        retained: list[dict[str, Any]],
        known_tasks: dict[str, dict[str, Any]],
    ) -> tuple[Any, ...]:
        return tuple(
            (
                item.get("id"),
                item.get("timerId"),
                item.get("taskId"),
                item.get("phase"),
                item.get("status"),
                item.get("plannedDurationMs"),
                item.get("elapsedMs"),
                item.get("startedAt"),
                item.get("completedAt") or item.get("endedAt"),
                item.get("pending"),
                self._task_label(item.get("taskId"), known_tasks),
            )
            for item in retained
        )

    def _current_arrival_id(self) -> Any:
        current = self.history_list.currentItem()
        if current is None:
            return None
        return current.data(Qt.ItemDataRole.UserRole)

    def _scroll_position(self) -> tuple[int, int]:
        return (
            self.history_list.verticalScrollBar().value(),
            self.history_list.horizontalScrollBar().value(),
        )

    def _restore_arrival(
        self,
        current_id: Any,
        scroll: tuple[int, int],
        anchor: ReadingAnchor | None,
    ) -> None:
        restored = self._select_arrival(current_id)
        self.history_list.verticalScrollBar().setValue(scroll[0])
        self.history_list.horizontalScrollBar().setValue(scroll[1])
        # Rows inserted, removed, or resized above the current row must not
        # move it out of view mid-read.
        if restored and anchor is not None:
            self.history_list.restore_reading_anchor(anchor)

    def _select_arrival(self, arrival_id: Any) -> bool:
        if arrival_id is None:
            return False
        for row in range(self.history_list.count()):
            item = self.history_list.item(row)
            if item.data(Qt.ItemDataRole.UserRole) == arrival_id:
                self.history_list.setCurrentRow(row)
                return True
        return False

    def _render_header(self, retained: list[dict[str, Any]]) -> None:
        # DSK-18: every retained arrival is listed, so the badge counts them
        # instead of reading "N of N".
        count = len(retained)
        self.history_count.setText(self.strings.plural("arrivals.total", count))
        finished, minutes = focus_totals(Session.retained(retained), date.today())
        scope = self.strings.text("arrivals.scope")
        self.history_count.setToolTip(scope)
        self.history_count.setAccessibleDescription(scope)
        today = self.strings.plural("history.today", finished, minutes=minutes)
        self.history_scope.setText(today)
        self.history_list.setAccessibleDescription(
            self.strings.plural("arrivals.total_description", count)
        )

    def _render_item(
        self,
        item: dict[str, Any],
        known_tasks: dict[str, dict[str, Any]],
        *,
        locale: QLocale | None = None,
        date_format: str | None = None,
        locale_key: tuple[Any, ...] | None = None,
    ) -> None:
        phase_value = str(item.get("phase", "timer"))
        phase = self._phase_label(phase_value)
        task_label = self._task_label(item.get("taskId"), known_tasks)
        wording = arrival_minutes(item)
        when = item.get("completedAt") or item.get("endedAt")
        row_key = (
            "arrivals.row_planned" if wording.reads_as_planned else "arrivals.row"
        )
        text = self.strings.text(
            row_key,
            phase=phase,
            status=self.strings.text(wording.status_key),
            task=task_label,
            minutes=wording.minutes,
            when=self._time_label(
                when,
                locale=locale,
                date_format=date_format,
                locale_key=locale_key,
            ),
            pending=self.strings.text("arrivals.pending")
            if item.get("pending")
            else "",
        )
        row = QListWidgetItem(text, self.history_list)
        row.setData(Qt.ItemDataRole.UserRole, item.get("id"))
        row.setData(Qt.ItemDataRole.AccessibleTextRole, text.replace("\n", ", "))

    def _phase_label(self, phase: str) -> str:
        key = f"phase.{phase}"
        return self.strings.text(key) if key in self.strings.messages else phase

    def _task_label(
        self,
        task_id: str | None,
        known_tasks: dict[str, dict[str, Any]],
    ) -> str:
        task = known_tasks.get(task_id) if task_id else None
        if task:
            return task["title"]
        if task_id:
            return self.strings.text("task.deleted")
        return self.strings.text("task.unassigned")

    def _time_label(
        self,
        when: object,
        *,
        locale: QLocale | None = None,
        date_format: str | None = None,
        locale_key: tuple[Any, ...] | None = None,
    ) -> str:
        raw = when if type(when) is str else str(when)
        if locale is None:
            locale = QLocale()
        if date_format is None:
            date_format = locale.dateTimeFormat(QLocale.FormatType.ShortFormat)
        if locale_key is None:
            locale_key = (locale.name(), date_format, _local_tz_signature())
        cache_key = (raw, locale_key)
        cached = self._time_label_cache.get(cache_key)
        if cached is not None:
            return cached
        try:
            moment = datetime.fromisoformat(raw)
        except (ValueError, TypeError):
            return self.strings.text("arrivals.time_pending")
        # DSK-18: arrivals are retained for weeks, so a weekday alone is
        # ambiguous. The short date and time follow the system locale.
        local = QDateTime.fromMSecsSinceEpoch(round(moment.timestamp() * 1000))
        formatted = locale.toString(local, date_format)
        if len(self._time_label_cache) >= 2048:
            self._time_label_cache.clear()
        self._time_label_cache[cache_key] = formatted
        return formatted

    def _render_empty(self) -> None:
        text = self.strings.text("arrivals.empty")
        item = QListWidgetItem(text, self.history_list)
        item.setData(Qt.ItemDataRole.AccessibleTextRole, text.replace("\n", ", "))
        item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        # DSK-04: the notice is no arrival, so focus never marks it current;
        # the list description already announces the empty count.
        item.setFlags(Qt.ItemFlag.NoItemFlags)

    @staticmethod
    def stylesheet(palette: QPalette | None = None) -> str:
        # DSK-04: focus recolors the list border without changing its width,
        # so the viewport and the R54-D02 reading anchors keep their geometry.
        # The current row is painted only while the list has focus; the list
        # keeps NoSelection, so nothing reads as a selected arrival. The row
        # uses the railway tokens the window pins its highlight colors to.
        # DSK-09: rows carry no side padding. Qt wraps an item's text to the
        # full row width and adds item padding afterwards, so side padding
        # would make a wrapped row wider than the list and clip its last
        # line. The list's own padding keeps the text off the border.
        return """
        QLabel#countBadge { background: @platform; color: @porcelain; border: 2px solid @platform_deep; padding: 2px 8px; font-weight: bold; }
        QListWidget { background: palette(base); color: palette(text); border: 2px solid @border; outline: none; padding: 3px 8px; }
        QListWidget:focus { border-color: @signal; }
        QListWidget::item { border-bottom: 1px solid palette(alternate-base); padding: 7px 0px; }
        QListWidget::item:focus { background: @steel; color: @track; }
        """.replace("@platform_deep", PLATFORM_DEEP).replace("@platform", PLATFORM).replace(
            "@porcelain", PORCELAIN
        ).replace("@signal", signal_accent((palette or QApplication.palette()))).replace(
            "@steel", STEEL
        ).replace("@track", TRACK).replace(
            "@border", control_border((palette or QApplication.palette()))
        )

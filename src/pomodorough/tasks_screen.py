from __future__ import annotations

import hashlib
import sys
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Any, Callable

from PySide6.QtCore import QEvent, QObject, QPoint, QSettings, Qt, QTimer, Signal
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import (
    QAbstractItemDelegate,
    QAbstractItemView,
    QApplication,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QScrollArea,
    QStyledItemDelegate,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from .ui_motion import reveal
from .core import (
    normalize_task_title,
    shown_run_minutes,
    task_id_for_title,
    task_summaries_today,
)
from .localization import Strings
from .railway_palette import (
    PLATFORM,
    PLATFORM_DEEP,
    PORCELAIN,
    TICKET,
    control_border,
    signal_accent,
)
from .reflow_row import ReflowRow
from .task_assignment import TaskAssignment
from .task_completions import BoardCompletions
from .task_rename_merge import confirm_rename_merge
from .task_undo_banner import TaskUndoBanner

_DELETE_KEYS = (Qt.Key.Key_Delete, Qt.Key.Key_Backspace)
TITLE_COLUMN = 0
FOCUS_COLUMN = 4
START_COLUMN = 5
DONE_COLUMN = 6
_ACTION_COLUMNS = (START_COLUMN, FOCUS_COLUMN, DONE_COLUMN, 3)


class TaskRowDelegate(QStyledItemDelegate):
    """Show progress below the title, keeping the title alone in the editor."""

    def initStyleOption(self, option, index) -> None:
        super().initStyleOption(option, index)
        if index.column() == TITLE_COLUMN and (progress := index.data(Qt.ItemDataRole.UserRole)):
            option.text += "\u2028" + progress

    def sizeHint(self, option, index):
        size = super().sizeHint(option, index)
        if index.column() == TITLE_COLUMN:
            size.setHeight(max(size.height(), round(2.5 * option.fontMetrics.lineSpacing())))
        return size


class TaskFocusButton(QPushButton):
    labels: tuple[str, str]

    def nextCheckState(self) -> None:
        """Only the projected timer selection can change this indicator."""

    def show_selection(self, selected: bool) -> None:
        self.setChecked(selected)
        self.setText(self.labels[int(selected)])


@dataclass(frozen=True, slots=True)
class PendingDeletion:
    task_id: str
    title: str
    # Where the row stood, so Dismiss can focus the row that took its place.
    row: int


class _MemoryBoardPreferences:
    def __init__(self) -> None:
        self._values: dict[str, Any] = {}

    def value(self, key: str, default: Any = None, *, type: Any = None) -> Any:
        stored = self._values.get(key, default)
        return list(stored) if type is list and isinstance(stored, list) else stored

    def setValue(self, key: str, value: Any) -> None:
        self._values[key] = list(value) if isinstance(value, list) else value

    def remove(self, key: str) -> None:
        self._values.pop(key, None)


class TasksScreen(QFrame):
    completion_changed = Signal()
    board_error = Signal(str)
    add_task_requested = Signal(str)
    focus_task_requested = Signal(str)
    start_task_requested = Signal(str)
    delete_task_requested = Signal(str)
    rename_task_requested = Signal(str, str)
    # A delete is about to wait in the undo window. The owner of task
    # changes records it durably inside this emit, before the row hides.
    pending_delete_started = Signal(str)
    # The user pressed Undo; the owner forgets the recorded delete.
    pending_delete_undone = Signal()
    # The undo window opened or ended; a host re-places the banner.
    undo_window_changed = Signal()

    def __init__(self, strings: Strings, preferences_path: Path | None = None) -> None:
        super().__init__()
        self.strings = strings
        self._selected_task_id: str | None = None
        self._render_signature: tuple[Any, ...] | None = None
        self._last_render: tuple[list[dict[str, Any]], list[dict[str, Any]], bool] | None = None
        self._pending_deletion: PendingDeletion | None = None
        self._rename_target: tuple[str, str] | None = None
        self._in_layout_refresh = False
        self._compact_actions = False
        self._row_resize_timer = QTimer(self)
        self._row_resize_timer.setSingleShot(True)
        self._row_resize_timer.timeout.connect(self._resize_task_rows)
        self._scheduled_scroll: tuple[int, int, int, int] | None = None
        self.setObjectName("ticket")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 18)
        layout.setSpacing(10)
        layout.addLayout(self._build_header())
        self.assignment = TaskAssignment(strings)
        layout.addWidget(self.assignment)
        self._form = self._build_form()
        layout.addLayout(self._form)
        self._build_table(layout)
        self.can_start = True
        self._room: str | None = None
        self._preferences: Any = (
            QSettings(str(preferences_path), QSettings.Format.IniFormat)
            if preferences_path is not None
            else _MemoryBoardPreferences()
        )
        self.completions = BoardCompletions(self._preferences)
        self._done = self.completions.done
        self.backlog_button = QPushButton()
        self.backlog_button.setCheckable(True)
        self.backlog_button.toggled.connect(self._apply_board)
        self.backlog_button.hide()
        layout.addWidget(self.backlog_button)
        self._completed_button = QPushButton()
        self._completed_button.setCheckable(True)
        self._completed_button.hide()
        self._completed_button.toggled.connect(self._apply_board)
        layout.addWidget(self._completed_button)
        # Below the rows, so the banner never moves a row under the pointer.
        layout.addWidget(self._build_undo_banner())

    def use_workspace(self, room_id: str | None, account: str | None) -> None:
        if not isinstance(self._preferences, QSettings):
            return
        if room_id != self._room:
            if self._room is not None:
                self._preferences.endGroup()
            if room_id is not None:
                digest = hashlib.sha256(room_id.encode()).hexdigest()
                self._preferences.beginGroup(f"rooms/{digest}")
            self._room = room_id
            self.completions = BoardCompletions(self._preferences)
            self._done = self.completions.done
            self._render_signature = None
            self.search.clear()
            self.backlog_button.setChecked(False)
            self._completed_button.setChecked(False)
        if room_id is None and account:
            owner = hashlib.sha256(account.encode()).hexdigest()
            previous = self._preferences.value("boardOwner")
            if previous and previous != owner:
                self.clear_board_preferences()
            if previous != owner:
                self._preferences.setValue("boardOwner", owner)
                self._preferences.sync()

    def clear_board_preferences(self) -> None:
        self._done.clear()
        self._preferences.remove("boardOwner")
        self._preferences.remove("order")
        self._preferences.remove("completed")
        self._preferences.remove("taskCompletions")
        self._preferences.remove("pins")
        self._preferences.remove("pinDate")
        self._preferences.remove("estimates")
        self.completions = BoardCompletions(self._preferences)
        self.search.clear()
        self._render_signature = None
        if isinstance(self._preferences, QSettings):
            self._preferences.sync()
        self._completed_button.setChecked(False)
        self._completed_button.hide()

    def _build_header(self) -> QVBoxLayout:
        header = QVBoxLayout()
        self.task_title = QLabel(self.strings.text("task.board"))
        self.task_title.setObjectName("sectionTitle")
        self.task_title.setWordWrap(True)
        header.addWidget(self.task_title)
        self.task_title.setToolTip(self.strings.text("task.board_detail"))
        self.task_title.setAccessibleDescription(self.task_title.toolTip())
        self.task_totals = QLabel(self._empty_totals())
        self.task_totals.setObjectName("countBadge")
        self.task_totals.setWordWrap(True)
        header.addWidget(self.task_totals)
        return header

    def _empty_totals(self) -> str:
        return self.strings.text(
            "task.totals",
            count=0,
            unit=self.strings.text("task.pomodoro.other"),
            minutes=self.strings.text("duration.minutes", minutes=0).upper(),
        )

    def _build_form(self) -> ReflowRow:
        form = ReflowRow()
        create = QHBoxLayout()
        self.task_input = QLineEdit()
        self.task_input.setPlaceholderText(self.strings.text("task.placeholder"))
        self.task_input.setAccessibleName(self.strings.text("task.name_accessible"))
        self.task_input.returnPressed.connect(self._request_add_task)
        self.add_task_button = QPushButton(self.strings.text("task.add"))
        self.add_task_button.setObjectName("primaryButton")
        self.add_task_button.clicked.connect(self._request_add_task)
        self.search = QLineEdit()
        self.search.setPlaceholderText(self.strings.text("task.search"))
        self.search.setAccessibleName(self.strings.text("task.search"))
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self._apply_board)
        create.addWidget(self.task_input, 1)
        create.addWidget(self.add_task_button)
        form.addLayout(create, 2)
        form.addWidget(self.search, 1)
        return form

    def fit_form(self, viewport_width: int) -> None:
        # The scroll area can keep this screen wider than its viewport until
        # search moves below the title and Add button.
        margins = self.contentsMargins() + self.layout().contentsMargins()
        self._form.fit(viewport_width - margins.left() - margins.right())

    def _request_add_task(self) -> None:
        self.flush_pending_delete()
        self.add_task_requested.emit(self.task_input.text())

    def _build_undo_banner(self) -> TaskUndoBanner:
        banner = TaskUndoBanner(self.strings)
        banner.undo_requested.connect(self.undo_pending_delete)
        banner.dismiss_requested.connect(self.dismiss_pending_delete)
        self.undo_banner = banner
        self.undo_label = banner.label
        self.undo_button = banner.undo_button
        self.undo_dismiss_button = banner.dismiss_button
        return banner

    def rest_undo_banner(self, host_width: int) -> None:
        """Keep the banner under the table when a host does not dock it."""
        banner = self.undo_banner
        inset = self.width() - self.layout().contentsRect().width()
        banner.fit_width(host_width - inset)
        if banner.parentWidget() is self:
            return
        held_focus = banner.holds_focus()
        self.layout().addWidget(banner)
        banner.setVisible(self._pending_deletion is not None)
        if held_focus and banner.isVisible():
            banner.undo_button.setFocus()

    def link_undo_tab_order(self) -> None:
        """Tab reaches Undo, then Dismiss, right after the task rows."""
        banner = self.undo_banner
        last_row = self.task_table.rowCount() - 1
        before = self.task_table.cellWidget(last_row, 3) if last_row >= 0 else None
        if before is None:
            before = self.add_task_button
        if before.window() is not banner.window():
            return
        QWidget.setTabOrder(before, banner.undo_button)
        QWidget.setTabOrder(banner.undo_button, banner.dismiss_button)

    def _build_table(self, layout: QVBoxLayout) -> None:
        self.task_table = QTableWidget(0, 7)
        self.task_table.setAccessibleName(self.strings.text("task.board_accessible"))
        # DSK-16: name every way to rename, so a screen reader announces it.
        self.task_table.setAccessibleDescription(self.strings.text("task.rename_hint"))
        self.task_table.setHorizontalHeaderLabels(
            tuple(
                self.strings.text(f"task.column.{key}")
                for key in ("task", "finished", "time", "action")
            ) + tuple(self.strings.text(key) for key in ("phase.focus", "task.start", "task.done"))
        )
        self._configure_table_headers()
        grip = self.task_table.verticalHeader()
        grip.setSectionsMovable(True)
        grip.setSectionsClickable(True)
        self._applying_order = False
        grip.sectionMoved.connect(self._save_order)
        self.task_table.installEventFilter(self)
        self.task_table.viewport().installEventFilter(self)
        self.task_table.horizontalHeader().sectionResized.connect(
            self._schedule_row_resize
        )
        self.task_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.task_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.task_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.task_table.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.task_table.setTabKeyNavigation(False)
        self.task_table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.task_table.customContextMenuRequested.connect(self._show_task_context_menu)
        self.task_table.cellDoubleClicked.connect(self._cell_double_clicked)
        self.task_table.itemDelegate().closeEditor.connect(self._rename_editor_closed)
        self.task_table.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.task_table.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        layout.addWidget(self.task_table, 1)
        self.tasks_empty = QLabel(self.strings.text("task.empty"))
        self.tasks_empty.setObjectName("emptyState")
        self.tasks_empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        # B1: the hint wraps, so its longest line never widens the page past
        # the viewport and pushes the Add button out of view.
        self.tasks_empty.setWordWrap(True)
        layout.addWidget(self.tasks_empty, 1)

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        if event.type() == QEvent.Type.KeyPress and self._handle_table_key(
            watched, event
        ):
            return True
        if event.type() in (
            QEvent.Type.FontChange,
            QEvent.Type.StyleChange,
            QEvent.Type.LayoutRequest,
            QEvent.Type.FocusIn,
            QEvent.Type.Resize,
        ):
            self._schedule_row_resize()
        return super().eventFilter(watched, event)

    def _schedule_row_resize(self) -> None:
        # Wait for inherited styles and cell widgets to finish updating their hints.
        if self._in_layout_refresh:
            return
        table = self.task_table
        bar_v = table.verticalScrollBar()
        bar_h = table.horizontalScrollBar()
        # A temporary viewport expansion can clamp the scroll before the range rebounds.
        if self._scheduled_scroll is None or self._scheduled_scroll[0] > bar_v.maximum():
            self._scheduled_scroll = (
                bar_v.value(),
                bar_h.value(),
                bar_v.maximum(),
                bar_h.maximum(),
            )
        self._row_resize_timer.start()

    @staticmethod
    def _restore_task_scroll(
        table: QTableWidget,
        scheduled: tuple[int, int, int, int] | None,
    ) -> tuple[int, int] | None:
        bar_v = table.verticalScrollBar()
        bar_h = table.horizontalScrollBar()
        current = (bar_v.value(), bar_h.value())
        if scheduled is None:
            fresh_v = True
            fresh_h = True
        elif (scheduled[2], scheduled[3]) != (bar_v.maximum(), bar_h.maximum()):
            # Range collapse clamps values without any real scroll; fall
            # back to restoring instead of stranding the content.
            fresh_v = True
            fresh_h = True
        else:
            fresh_v = scheduled[0] == current[0]
            fresh_h = scheduled[1] == current[1]
        anchor = table.rowAt(0)
        anchor_offset = table.rowViewportPosition(anchor)
        header = table.horizontalHeader()
        was_blocked = header.blockSignals(True)
        try:
            table.resizeRowsToContents()
            table.resizeColumnToContents(3)
            table.doItemsLayout()
        finally:
            header.blockSignals(was_blocked)
        if fresh_h:
            table.horizontalScrollBar().setValue(current[1])
        if not fresh_v:
            # A newer scroll superseded this pass; leave it alone.
            return None
        table.verticalScrollBar().setValue(current[0])
        if 0 <= anchor < table.rowCount():
            # Rows above the viewport may have changed height, which moves
            # every row under the same per-pixel value. Keep the top row
            # where it was so the content does not jump.
            drift = table.rowViewportPosition(anchor) - anchor_offset
            if drift:
                bar_v.setValue(current[0] + drift)
        return (
            table.verticalScrollBar().value(),
            table.horizontalScrollBar().value(),
        )

    def _fit_row_actions(self) -> None:
        table = self.task_table
        if not table.rowCount():
            return
        action = table.cellWidget(0, DONE_COLUMN)
        if action is None:
            return
        metrics = action.fontMetrics()
        progress = self.strings.text("task.estimate_progress", count=10, goal=10)
        unit = self.strings.plural("task.sessions", 10)
        duration = self.strings.text("duration.hours_minutes", hours=2, minutes=30)
        title_need = max(
            table.fontMetrics().horizontalAdvance(self.strings.text("task.placeholder")),
            table.fontMetrics().horizontalAdvance(f"{progress} {unit} · {duration}"),
        )
        actions = [self.strings.text(key) for key in ("task.start", "task.done", "task.delete")]
        action_need = sum(metrics.horizontalAdvance(text) for text in actions)
        chrome = action.sizeHint().width() - metrics.horizontalAdvance(action.text())
        need = title_need + action_need + 3 * chrome + table.columnWidth(FOCUS_COLUMN)
        self._compact_actions = compact = table.viewport().width() < need
        for column in (START_COLUMN, DONE_COLUMN, 3):
            item = table.horizontalHeaderItem(column)
            label = "" if compact else table.cellWidget(0, column).toolTip()
            if item.text() != label:
                item.setText(label)
        for row in range(table.rowCount()):
            for column in (START_COLUMN, DONE_COLUMN, 3):
                button = table.cellWidget(row, column)
                if button is not None:
                    self._fit_action(button, compact)

    @staticmethod
    def _fit_action(button: QPushButton, compact: bool) -> None:
        label = button.property("shortLabel" if compact else "fullLabel")
        if label and button.text() != label:
            button.setText(label)

    def _resize_task_rows(self) -> None:
        if self._in_layout_refresh:
            return
        self._in_layout_refresh = True
        scroll_at_post: tuple[int, int] | None = None
        try:
            table = self.task_table
            scheduled = self._scheduled_scroll
            self._scheduled_scroll = None
            self._fit_row_actions()
            scroll_at_post = self._restore_task_scroll(table, scheduled)
            self._reserve_task_row()
            self._reflow_header_text()
        finally:
            self._in_layout_refresh = False
        # A newer scroll owns the table position when stale, but the page
        # can still hide the button (header growth moves the table), so a
        # reveal always runs: it only recenters a settled table.
        QTimer.singleShot(
            0,
            self,
            partial(self._deliver_focus_reveal, table_scroll=scroll_at_post),
        )

    def _deliver_focus_reveal(self, table_scroll: tuple[int, int] | None) -> None:
        # The receiver cancels this callback once the screen is destroyed,
        # but PySide6 drops exceptions raised by receiver-bound callbacks
        # instead of calling sys.excepthook. Report them to the installed
        # hook (the Sentry integration), as the receiver-free form does.
        try:
            self._reveal_focused_delete(table_scroll)
        except Exception:
            sys.excepthook(*sys.exc_info())

    def _reveal_focused_delete(
        self, table_scroll: tuple[int, int] | None = None
    ) -> None:
        focused_id, row, column = self._focused_task_action()
        if focused_id is None:
            return
        button = self.task_table.cellWidget(row, column)
        if button is None:
            return
        table = self.task_table
        viewport = table.viewport()
        if (
            table_scroll is not None
            and table_scroll
            == (
                table.verticalScrollBar().value(),
                table.horizontalScrollBar().value(),
            )
            and not viewport.rect().contains(
                button.rect().translated(button.mapTo(viewport, QPoint()))
            )
        ):
            table.scrollTo(
                table.model().index(row, column),
                QAbstractItemView.ScrollHint.PositionAtCenter,
            )
        page = self.parentWidget()
        if page is not None and isinstance(page.parentWidget(), QScrollArea):
            page.parentWidget().ensureWidgetVisible(button, 0, 0)

    def tallest_row_height(self) -> int:
        table = self.task_table
        return max(
            (table.rowHeight(row) for row in range(table.rowCount())),
            default=table.verticalHeader().defaultSectionSize(),
        )

    def _reserve_task_row(self) -> None:
        # Keep one complete row reachable; the page scrolls instead of crushing it.
        table = self.task_table
        table.setMinimumHeight(
            table.horizontalHeader().height()
            + self.tallest_row_height()
            + table.horizontalScrollBar().sizeHint().height()
            + table.frameWidth() * 2
        )

    def _reflow_header_text(self) -> None:
        # Wrapped labels report a single-line minimum height, so the page
        # column would squeeze them vertically. Claim the wrapped height.
        # Clear first: heightForWidth honors the current minimum height,
        # which would freeze a stale enlarged value after font shrink.
        for label in (self.task_title, self.task_totals):
            width = label.width()
            if width <= 0 or not label.isVisible():
                continue
            label.setMinimumHeight(0)
            label.setMinimumHeight(label.heightForWidth(width))

    def _configure_table_headers(self) -> None:
        table = self.task_table
        table.setItemDelegate(TaskRowDelegate(table))
        table.setShowGrid(False)
        table.setWordWrap(False)
        table.setAlternatingRowColors(True)
        header = table.horizontalHeader()
        header.hide()
        for column in (1, 2):
            table.hideColumn(column)
        header.setSectionResizeMode(TITLE_COLUMN, QHeaderView.ResizeMode.Stretch)
        for index, column in enumerate(_ACTION_COLUMNS, 1):
            header.moveSection(header.visualIndex(column), index)
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)

    def render(
        self,
        tasks: list[dict[str, Any]],
        history: list[dict[str, Any]],
        *,
        mutations_enabled: bool,
        selected_task_id: str | None = None,
    ) -> None:
        selection_changed = selected_task_id != self._selected_task_id
        self._selected_task_id = selected_task_id
        self._last_render = (tasks, history, mutations_enabled)
        tasks = self._without_pending_deletion(tasks)
        signature = (
            self.can_start, self.assignment.isHidden(), self.assignment.next_only(),
            self._signature(tasks, history, mutations_enabled),
        )
        if signature == self._render_signature:
            if selection_changed:
                reveal(self.task_table)
                for row in range(self.task_table.rowCount()):
                    button = self.task_table.cellWidget(row, FOCUS_COLUMN)
                    button.show_selection(button.property("taskId") == selected_task_id)
            return
        self._render_signature = signature
        # Rows may move under an open title editor; drop the edit instead
        # of committing it into another task's cell.
        self._cancel_rename()
        summaries = task_summaries_today(tasks, history)
        self._render_totals(summaries)
        self.task_input.setEnabled(mutations_enabled)
        self.add_task_button.setEnabled(mutations_enabled)
        focused_action = self._focused_task_action()
        self._populate_task_table(tasks, summaries, mutations_enabled)
        self.task_table.setVisible(bool(tasks))
        self._apply_board()
        self.tasks_empty.setVisible(not tasks)
        reveal(self.tasks_empty)
        self._restore_action_focus(*focused_action)
        self.link_undo_tab_order()
        self._schedule_row_resize()

    def _save_order(self) -> None:
        if self._applying_order:
            return
        header = self.task_table.verticalHeader()
        ids = [self._row_id(header.logicalIndex(i)) for i in range(header.count())]
        if all(ids):
            self._preferences.setValue("order", ids)

    def _row_id(self, row: int) -> str:
        button = self.task_table.cellWidget(row, 3)
        return button.property("taskId") if button else ""

    def _apply_board(self) -> None:
        header = self.task_table.verticalHeader()
        order = self._preferences.value("order", [], type=list)
        rank = {task_id: index for index, task_id in enumerate(order)}
        rows = {row: self._row_id(row) for row in range(header.count())}
        pins = self._pins().intersection(rows.values()) - self._done
        backlog = set(rows.values()) - self._done - pins
        self.backlog_button.setVisible(bool(pins))
        self.backlog_button.setText(self.strings.text(
            "task.backlog_hide" if self.backlog_button.isChecked() else "task.backlog_show",
            today=len(pins), count=len(backlog),
        ))
        query = self.search.text().strip().casefold()
        sorted_rows = sorted(rows, key=lambda row: (
            rows[row] in self._done, rows[row] not in pins, rank.get(rows[row], len(rank))
        ))
        self._applying_order = True
        count = 0
        try:
            for index, row in enumerate(sorted_rows):
                if index != header.visualIndex(row):
                    header.moveSection(header.visualIndex(row), index)
                done = rows[row] in self._done
                count += int(done)
                title = self.task_table.item(row, TITLE_COLUMN)
                pinned = rows[row] in pins
                if title:
                    self._style_pin(title, pinned)
                    self._show_completion(row, title.text(), done)
                collapsed = pins and not pinned and not done and not self.backlog_button.isChecked()
                hidden = done and not self._completed_button.isChecked() or collapsed
                if query:
                    hidden = not title or query not in title.text().casefold()
                self.task_table.setRowHidden(row, bool(hidden))
        finally:
            self._applying_order = False
        self._completed_button.setVisible(bool(count))
        marker = "▾" if self._completed_button.isChecked() else "▸"
        self._completed_button.setText(f"{marker} {self.strings.text('arrivals.status.completed')} ({count})")
        reveal(self.task_table)

    def _style_pin(self, title: QTableWidgetItem, pinned: bool) -> None:
        hint = self.strings.text("task.title_tooltip", task=title.text())
        if pinned:
            hint += "\n" + self.strings.text("task.pinned")
        if title.toolTip() != hint:
            title.setToolTip(hint)
            title.setData(Qt.ItemDataRole.AccessibleDescriptionRole, hint)
        font = title.font()
        if font.bold() != pinned:
            font.setBold(pinned)
            title.setFont(font)

    def _toggle_done(self, task_id: str) -> None:
        try:
            self.completions.toggle(task_id)
        except OSError:
            self.board_error.emit(self.strings.text("task.save_failed"))
            return
        self._completed_button.setChecked(False)
        self.refresh_completions()
        self.completion_changed.emit()

    def refresh_completions(self) -> None:
        if self._done != self.completions.done:
            self._done = self.completions.done
            self._apply_board()

    def _pins(self) -> set[str]:
        if self._preferences.value("pinDate") != datetime.now().date().isoformat():
            return set()
        return set(self._preferences.value("pins", [], type=list))

    def _toggle_pin(self, task_id: str) -> None:
        pins = self._pins() ^ {task_id}
        self._preferences.setValue("pinDate", datetime.now().date().isoformat())
        self._preferences.setValue("pins", sorted(pins))
        self._apply_board()

    def estimate_for(self, task_id: str) -> int:
        return self._coerce_count(self._preferences.value(f"estimates/{task_id}", 0))

    def _request_estimate(self, task_id: str) -> None:
        board = self.completions
        count, accepted = QInputDialog.getInt(
            self, self.strings.text("task.estimate"), self.strings.text("task.estimate_detail"),
            self.estimate_for(task_id), 0,
        )
        if accepted and board is self.completions:
            self._preferences.setValue(f"estimates/{task_id}", count)
            self._render_signature = None
            self._rerender()

    def _populate_task_table(
        self,
        tasks: list[dict[str, Any]],
        summaries: dict[str, dict[str, Any]],
        mutations_enabled: bool,
    ) -> None:
        header = self.task_table.horizontalHeader()
        self.task_table.setUpdatesEnabled(False)
        for column in _ACTION_COLUMNS:
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.Interactive)
        try:
            self._remove_replaced_actions(tasks)
            self.task_table.setColumnHidden(START_COLUMN, not self.can_start)
            self.task_table.setRowCount(len(tasks))
            for row, task in enumerate(tasks):
                self._render_task_row(
                    row,
                    task,
                    self._summary_for(task, summaries),
                    mutations_enabled,
                )
        finally:
            for column in _ACTION_COLUMNS:
                header.setSectionResizeMode(
                    column, QHeaderView.ResizeMode.ResizeToContents
                )
            self.task_table.setUpdatesEnabled(True)

    def _remove_replaced_actions(self, tasks: list[dict[str, Any]]) -> None:
        # Qt defers destruction of replaced cell widgets. They can otherwise
        # cover a different task after a resize in the same event loop turn.
        for row in range(self.task_table.rowCount()):
            task = tasks[row] if row < len(tasks) else None
            task_id = task.get("id") if isinstance(task, dict) else None
            for column in _ACTION_COLUMNS:
                button = self.task_table.cellWidget(row, column)
                if button is not None and button.property("taskId") != task_id:
                    # Hiding a focused button would tab through the next rows
                    # and scroll them into view before we restore focus.
                    button.clearFocus()
                    self.task_table.removeCellWidget(row, column)
                    button.hide()

    def _without_pending_deletion(
        self, tasks: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        pending = self._pending_deletion
        if pending is None:
            return tasks
        return [
            task
            for task in tasks
            if not (isinstance(task, dict) and task.get("id") == pending.task_id)
        ]

    def _rerender(self) -> None:
        if self._last_render is None:
            return
        tasks, history, mutations_enabled = self._last_render
        self.render(
            tasks, history, mutations_enabled=mutations_enabled,
            selected_task_id=self._selected_task_id,
        )

    @staticmethod
    def _signature(
        tasks: list[dict[str, Any]],
        history: list[dict[str, Any]],
        mutations_enabled: bool,
    ) -> tuple[Any, ...]:
        return (
            datetime.now().astimezone().date(),
            mutations_enabled,
            tuple(
                (
                    task.get("id") if isinstance(task, dict) else None,
                    task.get("title") if isinstance(task, dict) else None,
                )
                for task in tasks
            ),
            tuple(
                (
                    item.get("id"),
                    item.get("taskId"),
                    item.get("phase"),
                    item.get("status"),
                    item.get("plannedDurationMs"),
                    item.get("elapsedMs"),
                    item.get("completedAt") or item.get("endedAt"),
                )
                for item in history
            ),
        )

    @staticmethod
    def _coerce_count(value: Any) -> int:
        try:
            return max(0, int(value))
        except (TypeError, ValueError):
            return 0

    @staticmethod
    def _summary_for(
        task: dict[str, Any], summaries: dict[str, dict[str, Any]]
    ) -> dict[str, Any]:
        # History-derived summaries may miss a task id (deleted/migrated
        # tasks, clock skew across days); render a zero placeholder
        # instead of raising KeyError mid-render.
        task_id = task.get("id") if isinstance(task, dict) else None
        summary = summaries.get(task_id)
        if summary is None and task_id is not None:
            summary = summaries.get(str(task_id))
        if isinstance(summary, dict):
            return summary
        return {"finished": 0, "timeMs": 0}

    def _render_totals(self, summaries: dict[str, dict[str, Any]]) -> None:
        total_finished = sum(
            self._coerce_count(summary.get("finished")) for summary in summaries.values()
        )
        total_ms = sum(
            self._coerce_count(summary.get("timeMs")) for summary in summaries.values()
        )
        self.task_totals.setText(
            self.strings.text(
                "task.totals",
                count=total_finished,
                unit=self.strings.plural("task.pomodoro", total_finished),
                minutes=self._format_task_time(total_ms).upper(),
            )
        )

    def _render_task_row(
        self,
        row: int,
        task: dict[str, Any],
        summary: dict[str, Any],
        mutations_enabled: bool,
    ) -> None:
        title = task.get("title") if isinstance(task, dict) else None
        title = title if isinstance(title, str) and title else ""
        task_id = task.get("id") if isinstance(task, dict) else None
        task_id = task_id if isinstance(task_id, str) else ""
        finished = summary.get("finished", 0) if isinstance(summary, dict) else 0
        time_ms = summary.get("timeMs", 0) if isinstance(summary, dict) else 0
        self._set_text_cell(row, 0, title, None)
        estimate = self.estimate_for(task_id)
        progress = (self.strings.text("task.estimate_progress", count=finished, goal=estimate)
                    if estimate else str(finished))
        self._set_text_cell(row, 1, progress, Qt.AlignmentFlag.AlignCenter)
        self._set_text_cell(
            row, 2, self._format_task_time(time_ms), Qt.AlignmentFlag.AlignCenter
        )
        unit = self.strings.plural("task.sessions", estimate or finished)
        detail = f"{progress} {unit} · {self._format_task_time(time_ms)}"
        item = self.task_table.item(row, TITLE_COLUMN)
        item.setData(Qt.ItemDataRole.UserRole, detail)
        item.setData(Qt.ItemDataRole.AccessibleTextRole, f"{title} · {detail}")
        self.task_table.setVerticalHeaderItem(row, QTableWidgetItem("⠿"))
        self._render_buttons(row, task_id, title, mutations_enabled)
        self._render_delete_cell(row, task_id, title, mutations_enabled)

    def _render_buttons(
        self, row: int, task_id: str, title: str, mutations_enabled: bool
    ) -> None:
        def button_for(column: int, action: Callable[[str], None]) -> QPushButton:
            button = self.task_table.cellWidget(row, column)
            if button is None:
                button = QPushButton()
                if column == START_COLUMN:
                    button.setObjectName("startTask")
                button.setProperty("taskId", task_id)
                button.installEventFilter(self)
                button.clicked.connect(lambda: action(task_id))
                self.task_table.setCellWidget(row, column, button)
            button.setEnabled(mutations_enabled and bool(task_id))
            return button

        start = button_for(START_COLUMN, self.start_task_requested.emit)
        start.setProperty("shortLabel", "▶")
        start.setProperty("fullLabel", self.strings.text("task.start"))
        start.setText(self.strings.text("task.start"))
        start.setToolTip(start.text())
        start.setAccessibleName(self.strings.text("task.action_name", action=start.text(), task=title))
        self._render_focus_cell(row, task_id, title, mutations_enabled)
        button_for(DONE_COLUMN, self._toggle_done)

    def _show_completion(self, row: int, title: str, completed: bool) -> None:
        start = self.task_table.cellWidget(row, START_COLUMN)
        done = self.task_table.cellWidget(row, DONE_COLUMN)
        start.setEnabled(self.can_start and done.isEnabled() and not completed)
        action = self.strings.text("task.reopen" if completed else "task.done")
        done.setProperty("shortLabel", "✓" if completed else "☐")
        done.setProperty("fullLabel", ("✓ " if completed else "") + action)
        self._fit_action(done, self._compact_actions)
        done.setToolTip(action)
        done.setAccessibleName(self.strings.text("task.action_name", action=action, task=title))

    def _render_focus_cell(
        self, row: int, task_id: str, title: str, mutations_enabled: bool
    ) -> None:
        button = self.task_table.cellWidget(row, FOCUS_COLUMN)
        if button is None or button.property("taskId") != task_id:
            button = TaskFocusButton()
            button.setCheckable(True)
            button.setProperty("taskId", task_id)
            button.installEventFilter(self)
            button.clicked.connect(lambda: self._select_focus(task_id))
            self.task_table.setCellWidget(row, FOCUS_COLUMN, button)
        button.setAccessibleName(
            self.strings.text("task.focus_accessible", title=title)
        )
        switch = not self.can_start and not self.assignment.isHidden() and not self.assignment.next_only()
        hint = "task.switch_detail" if switch else "task.next_detail"
        if self.assignment.isHidden():
            hint = "task.upcoming_hint"
        keys = ("task.move_here", "task.current") if switch else ("task.use_next", "task.queued")
        button.labels = tuple(self.strings.text(key) for key in keys)
        if not self.can_start:
            button.setAccessibleName(
                self.strings.text("task.action_name", action=button.labels[0], task=title)
            )
        button.setToolTip(self.strings.text(hint))
        button.setEnabled(mutations_enabled and bool(task_id))
        button.show_selection(task_id == self._selected_task_id)

    def _select_focus(self, task_id: str) -> None:
        if task_id != self._selected_task_id:
            self.focus_task_requested.emit(task_id)

    def _set_text_cell(
        self, row: int, column: int, text: str, alignment: Qt.AlignmentFlag | None
    ) -> None:
        existing = self.task_table.item(row, column)
        text_changed = False
        if existing is None:
            cell = QTableWidgetItem(text)
            if alignment is not None:
                cell.setTextAlignment(alignment)
            if column != TITLE_COLUMN:
                cell.setFlags(cell.flags() & ~Qt.ItemFlag.ItemIsEditable)
            self.task_table.setItem(row, column, cell)
            existing = cell
            text_changed = True
        elif existing.text() != text:
            existing.setText(text)
            text_changed = True
        if column == TITLE_COLUMN and text_changed:
            # DSK-16: an elided title shows in full, with the ways to rename.
            existing.setToolTip(self.strings.text("task.title_tooltip", task=text))

    def _render_delete_cell(
        self, row: int, task_id: str, title: str, mutations_enabled: bool
    ) -> None:
        accessible = self.strings.text("task.delete_accessible", task=title)
        existing = self.task_table.cellWidget(row, 3)
        if existing is not None and existing.property("taskId") == task_id:
            existing.setAccessibleName(accessible)
            existing.setEnabled(mutations_enabled)
            return
        delete = QPushButton(self.strings.text("task.delete"))
        delete.setObjectName("dangerButton")
        delete.setProperty("shortLabel", "×")
        delete.setProperty("fullLabel", delete.text())
        delete.setToolTip(self.strings.text("task.delete"))
        delete.setProperty("taskId", task_id)
        delete.setAccessibleName(accessible)
        delete.setEnabled(mutations_enabled)
        delete.installEventFilter(self)
        delete.clicked.connect(
            lambda checked=False, task_id=task_id: self._request_delete(task_id)
        )
        self.task_table.setCellWidget(row, 3, delete)

    # Deletion is deferred so the row can be restored from the banner. The
    # undo window has no timeout: it ends on Undo, Dismiss, another delete,
    # an add or rename, or when the owner flushes it (leaving the Tasks
    # screen, a timer action, the window hiding, minimizing or closing).
    # Switching to another application keeps the window open; the owner's
    # durable record covers a process that dies meanwhile.

    def _request_delete(self, task_id: str) -> None:
        if not task_id:
            return
        self.flush_pending_delete()
        title = self._title_for(task_id)
        row = self._row_for_delete_id(task_id)
        self._pending_deletion = PendingDeletion(task_id, title, row)
        self.pending_delete_started.emit(task_id)
        if self._pending_deletion is None:
            # The owner could not record the delete and withdrew it.
            return
        self.undo_banner.present(title)
        reveal(self.undo_banner)
        self.undo_window_changed.emit()
        self._rerender()

    def _title_for(self, task_id: str) -> str:
        tasks = self._last_render[0] if self._last_render is not None else []
        for task in tasks:
            if isinstance(task, dict) and task.get("id") == task_id:
                title = task.get("title")
                return title if isinstance(title, str) else ""
        return ""

    def pending_delete_task_id(self) -> str | None:
        pending = self._pending_deletion
        return pending.task_id if pending is not None else None

    def _clear_pending_delete(self) -> PendingDeletion | None:
        pending = self._pending_deletion
        self._pending_deletion = None
        self.undo_banner.setVisible(False)
        if pending is not None:
            self.undo_window_changed.emit()
        return pending

    def flush_pending_delete(self) -> None:
        """Request the deferred delete now; a no-op when nothing is pending."""
        pending = self._clear_pending_delete()
        if pending is None:
            return
        self.delete_task_requested.emit(pending.task_id)
        # The owner normally re-renders without the task inside the emit;
        # otherwise the hidden row comes back.
        self._rerender()

    def dismiss_pending_delete(self) -> None:
        """Complete the deferred delete because the user dismissed Undo."""
        held_focus = self.undo_banner.holds_focus()
        pending = self._pending_deletion
        self.flush_pending_delete()
        if not held_focus or pending is None:
            return
        # The row that took the deleted row's place, else the last row.
        neighbour = min(max(pending.row, 0), self.task_table.rowCount() - 1)
        button = self.task_table.cellWidget(neighbour, 3)
        (button if button is not None else self.task_input).setFocus()

    def undo_pending_delete(self) -> None:
        pending = self._clear_pending_delete()
        if pending is None:
            return
        self.pending_delete_undone.emit()
        self._rerender()
        row = self._row_for_delete_id(pending.task_id)
        button = self.task_table.cellWidget(row, 3) if row >= 0 else None
        if button is not None:
            button.setFocus()

    # Keyboard: Delete/Backspace remove the targeted row, F2 renames it.

    def _handle_table_key(self, watched: QObject, event: QEvent) -> bool:
        if not isinstance(event, QKeyEvent) or self._rename_editor() is not None:
            return False
        if event.modifiers() & ~Qt.KeyboardModifier.KeypadModifier:
            return False
        key = event.key()
        if key not in _DELETE_KEYS and key != Qt.Key.Key_F2:
            return False
        task_id, row = self._keyboard_target(watched)
        if task_id is None:
            return False
        if key == Qt.Key.Key_F2:
            self._begin_rename(row)
        else:
            self._request_delete(task_id)
        return True

    def _keyboard_target(self, watched: QObject) -> tuple[str | None, int]:
        if isinstance(watched, QPushButton):
            row = self._row_for_delete_id(watched.property("taskId"))
        else:
            row = self.task_table.currentRow()
        task_id = self._task_id_at(row)
        return (task_id, row) if task_id is not None else (None, -1)

    def _cell_double_clicked(self, row: int, column: int) -> None:
        if column == TITLE_COLUMN:
            self._begin_rename(row)

    def _show_task_context_menu(self, position: QPoint) -> None:
        row = self.task_table.indexAt(position).row()
        if row < 0:
            row = self.task_table.currentRow()
        menu = self._task_context_menu(row)
        if menu is None:
            return
        menu.exec(self.task_table.viewport().mapToGlobal(position))
        menu.deleteLater()

    def _task_context_menu(self, row: int) -> QMenu | None:
        task_id = self._task_id_at(row)
        if task_id is None:
            return None
        menu = QMenu(self.task_table)
        board = self.completions
        completed = task_id in self._done

        def add(label: str, action: Callable[[], None]) -> None:
            # A modal menu can outlive a sync, an account switch or a room change.
            def trigger() -> None:
                if board is not self.completions or self._task_id_at(row) != task_id:
                    return
                if completed != (task_id in self._done):
                    return
                action()

            menu.addAction(label).triggered.connect(trigger)

        add(self.strings.text("task.rename"), lambda: self._begin_rename(row))
        if self.can_start and not completed:
            phase = self.strings.text("phase.focus").lower()
            add(self.strings.text("tray.primary.start", phase=phase),
                lambda: self.start_task_requested.emit(task_id))
        if not completed:
            pin = "task.unpin" if task_id in self._pins() else "task.pin"
            add(self.strings.text(pin), lambda: self._toggle_pin(task_id))
            add(self.strings.text("task.estimate"), lambda: self._request_estimate(task_id))
        label = "task.reopen" if completed else "task.mark_complete"
        add(self.strings.text(label), lambda: self._toggle_done(task_id))
        return menu

    def _begin_rename(self, row: int) -> None:
        task_id = self._task_id_at(row)
        item = self.task_table.item(row, TITLE_COLUMN) if row >= 0 else None
        if task_id is None or item is None or self._rename_editor() is not None:
            return
        self._rename_target = (task_id, item.text())
        self.task_table.setCurrentCell(row, TITLE_COLUMN)
        self.task_table.editItem(item)
        editor = self.task_table.cellWidget(row, TITLE_COLUMN)
        if editor is None:
            self._rename_target = None
            return
        editor.setAccessibleName(
            self.strings.text("task.rename_accessible", task=item.text())
        )

    def _task_id_at(self, row: int) -> str | None:
        button = self.task_table.cellWidget(row, 3) if row >= 0 else None
        if button is None or not button.isEnabled():
            return None
        task_id = button.property("taskId")
        return task_id if isinstance(task_id, str) and task_id else None

    def _rename_editor(self) -> QWidget | None:
        if self._rename_target is None:
            return None
        row = self._row_for_delete_id(self._rename_target[0])
        if row < 0:
            self._rename_target = None
            return None
        return self.task_table.cellWidget(row, TITLE_COLUMN)

    def _cancel_rename(self) -> None:
        editor = self._rename_editor()
        target = self._rename_target
        self._rename_target = None
        if editor is None or target is None:
            return
        row = self._row_for_delete_id(target[0])
        item = self.task_table.item(row, TITLE_COLUMN)
        if item is not None:
            self.task_table.closePersistentEditor(item)
            item.setText(target[1])

    def _rename_editor_closed(
        self, editor: QWidget, hint: QAbstractItemDelegate.EndEditHint
    ) -> None:
        target = self._rename_target
        if target is None:
            return
        self._rename_target = None
        task_id, original = target
        item = self.task_table.item(self._row_for_delete_id(task_id), TITLE_COLUMN)
        if item is None:
            return
        title = item.text()
        item.setText(original)
        if hint == QAbstractItemDelegate.EndEditHint.RevertModelCache:
            return
        # A blank title still goes to the controller, which refuses it with
        # the same sentence as the composer.
        if normalize_task_title(title) == normalize_task_title(original):
            return
        if not self._merge_confirmed(task_id, original, title):
            return
        self.flush_pending_delete()
        self.rename_task_requested.emit(task_id, title)

    def _merge_confirmed(self, task_id: str, original: str, title: str) -> bool:
        # DSK-16: a title that names another row joins the two tasks.
        target_row = self._row_for_delete_id(task_id_for_title(title))
        existing = self.task_table.item(target_row, TITLE_COLUMN)
        if target_row < 0 or existing is None:
            return True
        return confirm_rename_merge(self, self.strings, original, existing.text())

    def _focused_task_action(self) -> tuple[str | None, int, int]:
        focused = QApplication.focusWidget()
        if isinstance(focused, QPushButton) and focused.property("taskId"):
            task_id = focused.property("taskId")
            row = self._row_for_delete_id(task_id)
            for column in _ACTION_COLUMNS:
                if row >= 0 and self.task_table.cellWidget(row, column) is focused:
                    return task_id, row, column
        task_id, row = self._focused_delete_id()
        return task_id, row, 3

    def _focused_delete_id(self) -> tuple[str | None, int]:
        focused = QApplication.focusWidget()
        for row in range(self.task_table.rowCount()):
            if self.task_table.cellWidget(row, 3) is focused and focused is not None:
                value = focused.property("taskId")
                return (value if isinstance(value, str) else None, row)
        return (None, -1)

    def _row_for_delete_id(self, task_id: str) -> int:
        for row in range(self.task_table.rowCount()):
            button = self.task_table.cellWidget(row, 3)
            if button is not None and button.property("taskId") == task_id:
                return row
        return -1

    def _restore_action_focus(
        self, focused_id: str | None, focused_row: int, column: int
    ) -> None:
        if focused_id is None:
            return
        if self.task_table.rowCount() == 0:
            self.task_input.setFocus()
            return
        row = self._row_for_delete_id(focused_id)
        if row < 0:
            row = min(focused_row, self.task_table.rowCount() - 1)
        button = self.task_table.cellWidget(row, column)
        if button is not None and QApplication.focusWidget() is not button:
            button.setFocus()

    def _format_task_time(self, milliseconds: int) -> str:
        try:
            total_ms = max(0, int(milliseconds))
        except (TypeError, ValueError):
            total_ms = 0
        minutes = shown_run_minutes(total_ms)
        hours, remaining = divmod(minutes, 60)
        if hours and remaining:
            return self.strings.text(
                "duration.hours_minutes", hours=hours, minutes=remaining
            )
        if hours:
            return self.strings.text("duration.hours", hours=hours)
        return self.strings.text("duration.minutes", minutes=remaining)

    @staticmethod
    def stylesheet() -> str:
        # DSK-04: focus recolors the table border without changing its width,
        # so focusing the table never reflows the rows.
        return """
        QLabel#countBadge { background: @platform; color: @porcelain; border: 2px solid @platform_deep; border-radius: 7px; padding: 2px 8px; font-weight: bold; }
        QLabel#emptyState { color: palette(text); padding: 24px; }
        QFrame#undoBanner { background: palette(base); color: palette(text); border: 2px solid @border; padding: 2px 8px; }
        QTableWidget { background: palette(base); color: palette(text); border: 2px solid @border; gridline-color: palette(alternate-base); outline: none; }
        QTableWidget QPushButton:enabled { border-color: palette(base); background: palette(base); }
        QTableWidget QPushButton#dangerButton:enabled { border-color: palette(base); background: palette(base); }
        QTableWidget QPushButton#startTask:enabled { color: @platform; background: @ticket; }
        QTableWidget QPushButton:hover, QTableWidget QPushButton:focus, QTableWidget QPushButton#startTask:focus,
        QTableWidget QPushButton#dangerButton:focus, QTableWidget QPushButton#dangerButton:hover { border-color: @signal; }
        QTableWidget QPushButton[checkable="true"]:checked { background: @platform; color: @porcelain; }
        QTableWidget QPushButton[checkable="true"]:checked:disabled { background: palette(midlight); color: palette(window-text); border-color: palette(dark); }
        QTableWidget:focus { border-color: @signal; }
        QHeaderView::section { background: palette(button); color: palette(button-text); border: 1px solid palette(button); padding: 6px; font-weight: 800; }
        """.replace("@platform_deep", PLATFORM_DEEP).replace("@platform", PLATFORM).replace(
            "@porcelain", PORCELAIN
        ).replace("@ticket", TICKET).replace("@signal", signal_accent(QApplication.palette())).replace(
            "@border", control_border(QApplication.palette())
        )

"""Borderless Today/Later/Done task rows with hover/focus actions and drag-drop."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from PySide6.QtCore import QEvent, QMimeData, QPoint, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QDrag, QFontMetricsF, QKeyEvent, QMouseEvent, QPainter, QPen
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QSizePolicy,
    QWidget,
)

from .localization import Strings

TASK_MIME_TYPE = "application/x-pomodorough-task-id"


@dataclass(frozen=True)
class TaskRowData:
    task_id: str
    title: str
    section: str  # "today" | "later" | "done"
    finished_today: int
    estimate: int | None
    carried: bool = False
    future_day: str | None = None
    can_move_up: bool = False
    can_move_down: bool = False


class ElidingLabel(QLabel):
    """Single-line label that elides instead of forcing horizontal scroll."""

    def __init__(self, text: str = "", parent: QWidget | None = None) -> None:
        super().__init__(text, parent)
        self.setTextFormat(Qt.TextFormat.PlainText)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)

    def minimumSizeHint(self) -> QSize:
        hint = super().minimumSizeHint()
        return QSize(0, hint.height())

    def paintEvent(self, _event: Any) -> None:
        painter = QPainter(self)
        rect = self.contentsRect()
        elided = self.fontMetrics().elidedText(
            self.text(), Qt.TextElideMode.ElideRight, max(0, rect.width())
        )
        painter.setPen(self.palette().color(self.foregroundRole()))
        painter.setFont(self.font())
        painter.drawText(rect, self.alignment() | Qt.AlignmentFlag.AlignVCenter, elided)


class SessionMarks(QWidget):
    """Circle marks showing finished sessions of the task's estimate."""

    def __init__(self, strings: Strings, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._strings = strings
        self._done = 0
        self._estimate: int | None = None
        self.setObjectName("sessionMarks")
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Preferred)

    def set_counts(self, done: int, estimate: int | None) -> None:
        self._done = max(0, done)
        self._estimate = estimate if estimate and estimate > 0 else None
        total = max(self._done, self._estimate or 0)
        if self._estimate:
            label = self._strings.text(
                "today.row.marks_accessible", done=self._done, total=self._estimate
            )
        elif self._done:
            label = self._strings.text("today.row.marks_done_accessible", done=self._done)
        else:
            label = ""
        self.setAccessibleName(label)
        self.setVisible(total > 0)
        self.updateGeometry()
        self.update()

    def _dot_metrics(self) -> tuple[float, float, int]:
        line = max(12.0, QFontMetricsF(self.font()).height())
        diameter = max(6.0, line * 0.48)
        gap = max(3.0, diameter * 0.45)
        total = min(12, max(self._done, self._estimate or 0))
        return diameter, gap, total

    def sizeHint(self) -> QSize:
        diameter, gap, total = self._dot_metrics()
        if total <= 0:
            return QSize(0, 0)
        width = round(total * diameter + max(0, total - 1) * gap + 4)
        return QSize(width, round(diameter + 6))

    def paintEvent(self, _event: Any) -> None:
        diameter, gap, total = self._dot_metrics()
        if total <= 0:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        ink = self.palette().color(self.foregroundRole())
        painter.setPen(QPen(ink, 1.5))
        y = (self.height() - diameter) / 2
        x = 2.0
        for index in range(total):
            painter.setBrush(ink if index < self._done else Qt.BrushStyle.NoBrush)
            painter.drawEllipse(QRectF(x, y, diameter, diameter))
            x += diameter + gap


class TodayTaskRow(QFrame):
    """Borderless task row: title + marks at rest, actions on hover/focus/select."""

    start_requested = Signal(str)
    plan_toggled = Signal(str, str)  # task_id, current_section
    done_toggled = Signal(str)
    move_requested = Signal(str, int)  # task_id, -1 or +1
    rename_requested = Signal(str)
    estimate_requested = Signal(str, object)  # task_id, int | None
    delete_requested = Signal(str)
    dropped_on_row = Signal(str, str, str)  # dragged_id, target_id, "before"|"after"
    row_activated = Signal(str)

    def __init__(
        self, strings: Strings, data: TaskRowData, parent: QWidget | None = None
    ) -> None:
        super().__init__(parent)
        self.strings = strings
        self.data = data
        self._hovered = False
        self._selected = False
        self._drag_origin: QPoint | None = None
        self.setObjectName("todayTaskRow")
        self.setProperty("hot", False)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setAcceptDrops(data.section == "today")
        self.setAttribute(Qt.WidgetAttribute.WA_Hover, True)
        self._build_ui()
        self.update_data(data)

    def _build_ui(self) -> None:
        row = QHBoxLayout(self)
        row.setContentsMargins(10, 6, 10, 6)
        row.setSpacing(8)
        self.grip = QLabel("⋮⋮")
        self.grip.setObjectName("rowGrip")
        self.title_label = ElidingLabel()
        self.title_label.setObjectName("rowTitle")
        self.day_label = QLabel()
        self.day_label.setObjectName("rowFutureDay")
        self.day_label.setTextFormat(Qt.TextFormat.PlainText)
        self.marks = SessionMarks(self.strings, self)
        self._build_actions()
        row.addWidget(self.grip)
        row.addWidget(self.title_label, 1)
        row.addWidget(self.day_label)
        row.addWidget(self.marks)
        for button in (
            self.start_button,
            self.plan_button,
            self.done_button,
            self.more_button,
        ):
            row.addWidget(button)

    def _build_actions(self) -> None:
        self.start_button = QPushButton(self.strings.text("today.row.start"))
        self.start_button.setObjectName("rowStartButton")
        self.start_button.clicked.connect(lambda: self.start_requested.emit(self.data.task_id))
        self.plan_button = QPushButton()
        self.plan_button.setObjectName("rowActionButton")
        self.plan_button.clicked.connect(
            lambda: self.plan_toggled.emit(self.data.task_id, self.data.section)
        )
        self.done_button = QPushButton()
        self.done_button.setObjectName("rowActionButton")
        self.done_button.clicked.connect(lambda: self.done_toggled.emit(self.data.task_id))
        self.more_button = QPushButton("⋯")
        self.more_button.setObjectName("rowActionButton")
        self.more_button.setAccessibleName(self.strings.text("today.row.more"))
        self.more_button.clicked.connect(self._open_menu)
        for btn in (self.start_button, self.plan_button, self.done_button, self.more_button):
            btn.setFocusPolicy(Qt.FocusPolicy.TabFocus)
            btn.installEventFilter(self)
            btn.hide()

    def update_data(self, data: TaskRowData) -> None:
        self.data = data
        self.setAcceptDrops(data.section == "today")
        self.grip.setVisible(data.section in {"today", "later"})
        self.title_label.setText(data.title)
        self.title_label.setToolTip(data.title)
        self.setAccessibleName(data.title)
        self.day_label.setText(
            self.strings.text("today.row.planned_for", day=data.future_day)
            if data.future_day
            else ""
        )
        self.day_label.setVisible(bool(data.future_day))
        self.marks.set_counts(data.finished_today, data.estimate)
        is_done = data.section == "done"
        self.start_button.setAccessibleName(
            self.strings.text("task.action_name", action=self.strings.text("today.row.start"), task=data.title)
        )
        plan_text = self.strings.text(
            "today.row.later" if data.section == "today" else "today.row.do_today"
        )
        self.plan_button.setText(plan_text)
        done_text = self.strings.text("today.row.reopen" if is_done else "today.row.done")
        self.done_button.setText(done_text)
        self._sync_action_visibility()

    def set_selected(self, selected: bool) -> None:
        if self._selected == selected:
            return
        self._selected = selected
        self._sync_action_visibility()

    def _is_hot(self) -> bool:
        return self._hovered or self._selected or self.hasFocus() or self._child_has_focus()

    def _child_has_focus(self) -> bool:
        focused = QApplication.focusWidget()
        return focused is not None and self.isAncestorOf(focused)

    def _sync_action_visibility(self) -> None:
        hot = self._is_hot()
        if self.property("hot") != hot:
            self.setProperty("hot", hot)
            self.style().unpolish(self)
            self.style().polish(self)
        is_done = self.data.section == "done"
        self.start_button.setVisible(hot and not is_done)
        self.plan_button.setVisible(hot and not is_done)
        self.done_button.setVisible(hot)
        self.more_button.setVisible(hot)
        show_marks = (not hot) and (
            self.data.finished_today > 0 or bool(self.data.estimate)
        )
        self.marks.setVisible(show_marks)

    def _open_menu(self) -> None:
        menu = QMenu(self)
        is_done = self.data.section == "done"
        if not is_done:
            menu.addAction(self.strings.text("today.row.start")).triggered.connect(
                lambda: self.start_requested.emit(self.data.task_id)
            )
            plan_label = self.strings.text(
                "today.row.later" if self.data.section == "today" else "today.row.do_today"
            )
            menu.addAction(plan_label).triggered.connect(
                lambda: self.plan_toggled.emit(self.data.task_id, self.data.section)
            )
        self._add_reorder_and_edit_actions(menu, is_done)
        menu.exec(self.more_button.mapToGlobal(QPoint(0, self.more_button.height())))

    def _add_reorder_and_edit_actions(self, menu: QMenu, is_done: bool) -> None:
        if self.data.section == "today":
            up = menu.addAction(self.strings.text("today.row.move_up"))
            up.setEnabled(self.data.can_move_up)
            up.triggered.connect(lambda: self.move_requested.emit(self.data.task_id, -1))
            down = menu.addAction(self.strings.text("today.row.move_down"))
            down.setEnabled(self.data.can_move_down)
            down.triggered.connect(lambda: self.move_requested.emit(self.data.task_id, 1))
        menu.addAction(self.strings.text("today.row.rename")).triggered.connect(
            lambda: self.rename_requested.emit(self.data.task_id)
        )
        est_menu = menu.addMenu(self.strings.text("today.row.estimate"))
        est_menu.addAction(self.strings.text("today.row.estimate_clear")).triggered.connect(
            lambda: self.estimate_requested.emit(self.data.task_id, None)
        )
        for count in range(1, 13):
            label = self.strings.plural("today.row.estimate_value", count)
            est_menu.addAction(label).triggered.connect(
                lambda _checked=False, value=count: self.estimate_requested.emit(
                    self.data.task_id, value
                )
            )
        done_label = self.strings.text("today.row.reopen" if is_done else "today.row.done")
        menu.addAction(done_label).triggered.connect(
            lambda: self.done_toggled.emit(self.data.task_id)
        )
        menu.addSeparator()
        menu.addAction(self.strings.text("today.row.delete")).triggered.connect(
            lambda: self.delete_requested.emit(self.data.task_id)
        )

    def enterEvent(self, event: QEvent) -> None:
        self._hovered = True
        self._sync_action_visibility()
        super().enterEvent(event)

    def leaveEvent(self, event: QEvent) -> None:
        self._hovered = False
        self._sync_action_visibility()
        super().leaveEvent(event)

    def focusInEvent(self, event: Any) -> None:
        super().focusInEvent(event)
        self._sync_action_visibility()

    def focusOutEvent(self, event: Any) -> None:
        super().focusOutEvent(event)
        self._sync_action_visibility()

    def eventFilter(self, watched: Any, event: QEvent) -> bool:
        if event.type() in (QEvent.Type.FocusIn, QEvent.Type.FocusOut):
            self._sync_action_visibility()
        return super().eventFilter(watched, event)

    def keyPressEvent(self, event: QKeyEvent) -> None:
        key = event.key()
        mods = event.modifiers()
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and self.data.section != "done":
            self.start_requested.emit(self.data.task_id)
            return
        if mods & Qt.KeyboardModifier.AltModifier and self.data.section == "today":
            if key == Qt.Key.Key_Up and self.data.can_move_up:
                self.move_requested.emit(self.data.task_id, -1)
                return
            if key == Qt.Key.Key_Down and self.data.can_move_down:
                self.move_requested.emit(self.data.task_id, 1)
                return
        if key == Qt.Key.Key_T and self.data.section != "done":
            self.plan_toggled.emit(self.data.task_id, self.data.section)
            return
        if key == Qt.Key.Key_D:
            self.done_toggled.emit(self.data.task_id)
            return
        if key in (Qt.Key.Key_M, Qt.Key.Key_Menu):
            self._open_menu()
            return
        super().keyPressEvent(event)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_origin = event.position().toPoint()
            self.row_activated.emit(self.data.task_id)
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        if (
            self._drag_origin is None
            or not (event.buttons() & Qt.MouseButton.LeftButton)
            or self.data.section == "done"
        ):
            return
        distance = (event.position().toPoint() - self._drag_origin).manhattanLength()
        if distance < QApplication.startDragDistance():
            return
        drag = QDrag(self)
        mime = QMimeData()
        mime.setData(TASK_MIME_TYPE, self.data.task_id.encode("utf-8"))
        drag.setMimeData(mime)
        self._drag_origin = None
        drag.exec(Qt.DropAction.MoveAction)

    def dragEnterEvent(self, event: Any) -> None:
        if event.mimeData().hasFormat(TASK_MIME_TYPE):
            event.acceptProposedAction()

    def dropEvent(self, event: Any) -> None:
        raw = bytes(event.mimeData().data(TASK_MIME_TYPE)).decode("utf-8", errors="ignore")
        if not raw or raw == self.data.task_id:
            return
        position = "before" if event.position().y() < self.height() / 2 else "after"
        self.dropped_on_row.emit(raw, self.data.task_id, position)
        event.acceptProposedAction()

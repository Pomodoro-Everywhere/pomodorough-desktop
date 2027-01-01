"""Mountains view: Core history.landscape.v1 ridges, peak card, and accessible list."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from datetime import date, tzinfo
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QButtonGroup,
    QFrame,
    QHBoxLayout,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from .dial_spec import FOCUS, DialTheme
from .landscape import (
    RANGE_MODES,
    LandscapeSpan,
    build_spans,
    day_peak_summary,
    empty_landscape,
    range_heading,
    span_peak_summary,
    step_anchor,
)
from .landscape_canvas import LandscapeCanvas
from .localization import Strings
from .shared_core import LandscapeResult, SharedCoreError

LandscapeProvider = Callable[
    [list[dict[str, str]], list[dict[str, Any]]], LandscapeResult
]


class MountainsScreen(QWidget):
    """History landscape with Day, Week, Month, Quarter, and Year views."""

    def __init__(
        self,
        strings: Strings,
        landscape_provider: LandscapeProvider | None = None,
        *,
        anchor_date: date | None = None,
        tz: tzinfo | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.strings = strings
        self._provider = landscape_provider
        self._tz = tz
        self._mode: str = "day"
        self._anchor: date = anchor_date or date.today()
        self._history: list[dict[str, Any]] = []
        self._known_tasks: dict[str, dict[str, Any]] = {}
        self._now_ms: int | None = None
        self._spans: list[LandscapeSpan] = []
        self._landscape: LandscapeResult | None = None
        self.setObjectName("mountainsScreen")
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._build_ui()
        self.setFocusProxy(self.canvas)

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 8, 14, 14)
        layout.setSpacing(10)
        self._build_header(layout)
        self._build_range_bar(layout)
        self.canvas = LandscapeCanvas(self.strings, strip=False, parent=self)
        self.canvas.peak_selected.connect(self._on_canvas_peak_selected)
        self.canvas.peak_activated.connect(self._drill_peak)
        layout.addWidget(self.canvas, 3)
        self._build_detail_card(layout)
        self._build_peak_list(layout)

    def _build_header(self, layout: QVBoxLayout) -> None:
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        self.title = QLabel(self.strings.text("mountains.title"))
        self.title.setObjectName("sectionTitle")
        self.range_label = QLabel()
        self.range_label.setObjectName("mutedLabel")
        self.range_label.setWordWrap(True)
        self.prev_button = QPushButton(self.strings.text("mountains.prev"))
        self.prev_button.setAccessibleName(self.strings.text("mountains.prev_accessible"))
        self.prev_button.clicked.connect(lambda: self.step_period(-1))
        self.today_button = QPushButton(self.strings.text("nav.today"))
        self.today_button.clicked.connect(self.jump_today)
        self.next_button = QPushButton(self.strings.text("mountains.next"))
        self.next_button.setAccessibleName(self.strings.text("mountains.next_accessible"))
        self.next_button.clicked.connect(lambda: self.step_period(1))
        row.addWidget(self.title)
        row.addWidget(self.range_label, 1)
        row.addWidget(self.prev_button)
        row.addWidget(self.today_button)
        row.addWidget(self.next_button)
        layout.addLayout(row)

    def _build_range_bar(self, layout: QVBoxLayout) -> None:
        row = QHBoxLayout()
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(6)
        self.range_group = QButtonGroup(self)
        self.range_group.setExclusive(True)
        self.range_buttons: dict[str, QPushButton] = {}
        for mode in RANGE_MODES:
            button = QPushButton(self.strings.text(f"mountains.range.{mode}"))
            button.setObjectName("mountainsRangeButton")
            button.setCheckable(True)
            button.setChecked(mode == self._mode)
            button.clicked.connect(lambda _checked=False, m=mode: self.set_mode(m))
            self.range_group.addButton(button)
            self.range_buttons[mode] = button
            row.addWidget(button)
        row.addStretch(1)
        layout.addLayout(row)

    def _build_detail_card(self, layout: QVBoxLayout) -> None:
        self.detail_card = QFrame(self)
        self.detail_card.setObjectName("mountainsDetailCard")
        card = QHBoxLayout(self.detail_card)
        card.setContentsMargins(12, 8, 12, 8)
        card.setSpacing(10)
        text_col = QVBoxLayout()
        text_col.setContentsMargins(0, 0, 0, 0)
        text_col.setSpacing(2)
        self.detail_title = QLabel()
        self.detail_title.setObjectName("mountainsDetailTitle")
        self.detail_title.setTextFormat(Qt.TextFormat.PlainText)
        self.detail_title.setWordWrap(True)
        self.detail_meta = QLabel()
        self.detail_meta.setObjectName("mutedLabel")
        self.detail_meta.setTextFormat(Qt.TextFormat.PlainText)
        self.detail_meta.setWordWrap(True)
        text_col.addWidget(self.detail_title)
        text_col.addWidget(self.detail_meta)
        self.drill_button = QPushButton(self.strings.text("mountains.open_span"))
        self.drill_button.setObjectName("rowActionButton")
        self.drill_button.clicked.connect(self._drill_selected)
        self.drill_button.hide()
        card.addLayout(text_col, 1)
        card.addWidget(self.drill_button)
        layout.addWidget(self.detail_card)

    def _build_peak_list(self, layout: QVBoxLayout) -> None:
        self.peak_list = QListWidget(self)
        self.peak_list.setObjectName("mountainsPeakList")
        self.peak_list.setAccessibleName(self.strings.text("mountains.list_accessible"))
        self.peak_list.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding
        )
        self.peak_list.currentRowChanged.connect(self._on_list_row_changed)
        self.peak_list.itemActivated.connect(self._on_list_item_activated)
        layout.addWidget(self.peak_list, 2)

    def set_theme(self, theme: DialTheme) -> None:
        self.canvas.set_theme(theme)

    def mode(self) -> str:
        return self._mode

    def anchor(self) -> date:
        return self._anchor

    def set_mode(self, mode: str, anchor: date | None = None) -> None:
        if mode not in RANGE_MODES:
            return
        self._mode = mode
        if anchor is not None:
            self._anchor = anchor
        for key, btn in self.range_buttons.items():
            btn.blockSignals(True)
            btn.setChecked(key == mode)
            btn.blockSignals(False)
        self._rebuild()

    def step_period(self, delta: int) -> None:
        self._anchor = step_anchor(self._mode, self._anchor, delta)
        self._rebuild()

    def jump_today(self) -> None:
        self._anchor = date.today()
        self._rebuild()

    def render(
        self,
        history: list[dict[str, Any]],
        known_tasks: dict[str, dict[str, Any]],
        *,
        now_ms: int | None = None,
    ) -> None:
        self._history = list(history)
        self._known_tasks = dict(known_tasks)
        self._now_ms = now_ms
        self._rebuild()

    def _compute_landscape(self, spans: list[LandscapeSpan]) -> LandscapeResult:
        if self._provider is None:
            return empty_landscape(spans)
        try:
            result = self._provider([span.to_core() for span in spans], self._history)
        except (OSError, sqlite3.Error, SharedCoreError, ValueError):
            return empty_landscape(spans)
        return result if isinstance(result, LandscapeResult) else empty_landscape(spans)

    def _rebuild(self) -> None:
        self._spans = build_spans(self._mode, self._anchor, self._tz)
        self.range_label.setText(range_heading(self._mode, self._spans))
        landscape = self._compute_landscape(self._spans)
        self._landscape = landscape
        can_drill = self._mode != "day"
        self.canvas.set_landscape(
            landscape, now_ms=self._now_ms, can_drill=can_drill
        )
        self._populate_list(landscape)
        self._sync_selection_detail(self.canvas.selected_peak())

    def _peak_summary(
        self,
        peak: dict[str, Any],
        history_by_id: dict[str, dict[str, Any]],
    ) -> tuple[str, str]:
        if self._mode == "day":
            return day_peak_summary(
                peak,
                history_by_id,
                self._known_tasks,
                self.strings,
                tz=self._tz,
            )
        return span_peak_summary(
            peak, self._spans, history_by_id, self._known_tasks, self.strings
        )

    def _populate_list(self, landscape: LandscapeResult) -> None:
        history_by_id = {
            str(item.get("id") or ""): item
            for item in self._history
            if isinstance(item, dict) and item.get("id")
        }
        self.peak_list.blockSignals(True)
        self.peak_list.clear()
        for peak in landscape.peaks:
            title, meta = self._peak_summary(peak, history_by_id)
            item = QListWidgetItem(f"{title} — {meta}")
            item.setData(Qt.ItemDataRole.UserRole, (title, meta))
            self.peak_list.addItem(item)
        selected = self.canvas.selected_peak()
        if selected is not None and 0 <= selected < self.peak_list.count():
            self.peak_list.setCurrentRow(selected)
        self.peak_list.blockSignals(False)

    def _sync_selection_detail(self, index: int | None) -> None:
        if (
            self._landscape is None
            or index is None
            or not 0 <= index < self.peak_list.count()
        ):
            self.detail_title.setText(self.strings.text("mountains.empty_title"))
            self.detail_meta.setText(self.strings.text("mountains.empty_hint"))
            self.drill_button.hide()
            return
        item = self.peak_list.item(index)
        title, meta = item.data(Qt.ItemDataRole.UserRole)
        self.detail_title.setText(str(title))
        self.detail_meta.setText(str(meta))
        self.drill_button.setVisible(self._can_drill_peak(index))

    def _can_drill_peak(self, index: int) -> bool:
        if self._mode == "day" or self._landscape is None:
            return False
        if not 0 <= index < len(self._landscape.peaks):
            return False
        span_idx = int(self._landscape.peaks[index].get("span", -1))
        return (
            0 <= span_idx < len(self._spans)
            and self._spans[span_idx].drill_mode is not None
        )

    def _on_canvas_peak_selected(self, index: int) -> None:
        self.peak_list.blockSignals(True)
        if 0 <= index < self.peak_list.count():
            self.peak_list.setCurrentRow(index)
        self.peak_list.blockSignals(False)
        self._sync_selection_detail(index)

    def _on_list_row_changed(self, row: int) -> None:
        if row < 0:
            return
        self.canvas.set_selected_peak(row)
        self._sync_selection_detail(row)

    def _on_list_item_activated(self, item: QListWidgetItem) -> None:
        row = self.peak_list.row(item)
        if row >= 0:
            self._drill_peak(row)

    def _drill_selected(self) -> None:
        selected = self.canvas.selected_peak()
        if selected is not None:
            self._drill_peak(selected)

    def _drill_peak(self, index: int) -> None:
        if not self._can_drill_peak(index) or self._landscape is None:
            return
        span_idx = int(self._landscape.peaks[index]["span"])
        target = self._spans[span_idx]
        if target.drill_mode and target.drill_anchor is not None:
            self.set_mode(target.drill_mode, target.drill_anchor)


__all__ = ["FOCUS", "MountainsScreen"]

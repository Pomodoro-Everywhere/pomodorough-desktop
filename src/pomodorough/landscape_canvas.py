"""QPainter canvas drawing straight-segment ridges from history.landscape.v1."""

from __future__ import annotations

from PySide6.QtCore import QPointF, QRectF, QSize, Qt, Signal
from PySide6.QtGui import (
    QColor,
    QKeyEvent,
    QLinearGradient,
    QMouseEvent,
    QPainter,
    QPainterPath,
    QPaintEvent,
    QPen,
    QPolygonF,
)
from PySide6.QtWidgets import QSizePolicy, QWidget

from .dial_spec import BRAND_SIGNAL, FOCUS, DialTheme
from .landscape import window_fraction
from .localization import Strings
from .shared_core import LandscapeResult

_COORD_MAX = 10_000.0


def _to_canvas(rect: QRectF, x: int, y: int) -> QPointF:
    px = rect.left() + (x / _COORD_MAX) * rect.width()
    py = rect.bottom() - (y / _COORD_MAX) * rect.height()
    return QPointF(px, py)


def _ridge_polygon(
    rect: QRectF, points: tuple[tuple[int, int], ...]
) -> QPolygonF:
    if not points:
        return QPolygonF()
    coords = [_to_canvas(rect, x, y) for x, y in points]
    first_x = coords[0].x()
    last_x = coords[-1].x()
    bottom = rect.bottom()
    return QPolygonF([QPointF(first_x, bottom), *coords, QPointF(last_x, bottom)])


class LandscapeCanvas(QWidget):
    """Draws far and near ridges directly from Core integer points."""

    peak_selected = Signal(int)
    peak_activated = Signal(int)

    def __init__(
        self,
        strings: Strings,
        *,
        strip: bool = False,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self.strings = strings
        self.strip = strip
        self._theme: DialTheme = FOCUS
        self._landscape: LandscapeResult | None = None
        self._now_ms: int | None = None
        self._selected_peak: int | None = None
        self._can_drill = False
        self.setObjectName("mountainsStripCanvas" if strip else "mountainsCanvas")
        self.setSizePolicy(
            QSizePolicy.Policy.Expanding,
            QSizePolicy.Policy.Fixed if strip else QSizePolicy.Policy.Expanding,
        )
        self.setFocusPolicy(
            Qt.FocusPolicy.NoFocus if strip else Qt.FocusPolicy.StrongFocus
        )
        self.setAccessibleName(
            strings.text("today.open_mountains" if strip else "mountains.canvas_accessible")
        )

    def sizeHint(self) -> QSize:
        line = max(12, self.fontMetrics().height())
        if self.strip:
            return QSize(line * 16, round(line * 2.4))
        return QSize(line * 26, round(line * 11.5))

    def minimumSizeHint(self) -> QSize:
        line = max(12, self.fontMetrics().height())
        if self.strip:
            return QSize(line * 8, round(line * 2.0))
        return QSize(line * 14, round(line * 7.5))

    def set_theme(self, theme: DialTheme) -> None:
        if theme != self._theme:
            self._theme = theme
            self.update()

    def set_landscape(
        self,
        landscape: LandscapeResult,
        *,
        now_ms: int | None = None,
        selected_peak: int | None = None,
        can_drill: bool = False,
    ) -> None:
        self._landscape = landscape
        self._now_ms = now_ms
        self._can_drill = can_drill
        count = len(landscape.peaks)
        if selected_peak is not None and 0 <= selected_peak < count:
            self._selected_peak = selected_peak
        elif count > 0 and not self.strip:
            self._selected_peak = count - 1
        else:
            self._selected_peak = None
        self._sync_accessible_description()
        self.update()

    def set_selected_peak(self, index: int | None) -> None:
        if self._landscape is None:
            return
        count = len(self._landscape.peaks)
        next_index = index if index is not None and 0 <= index < count else None
        if next_index != self._selected_peak:
            self._selected_peak = next_index
            self._sync_accessible_description()
            self.update()

    def selected_peak(self) -> int | None:
        return self._selected_peak

    def _sync_accessible_description(self) -> None:
        count = len(self._landscape.peaks) if self._landscape else 0
        if count == 0:
            self.setAccessibleDescription(self.strings.text("mountains.empty_accessible"))
            return
        self.setAccessibleDescription(
            self.strings.plural("mountains.peaks_accessible", count)
        )

    def _plot_rect(self) -> QRectF:
        pad_x = 0.0 if self.strip else 4.0
        pad_top = 2.0 if self.strip else 8.0
        return QRectF(
            pad_x,
            pad_top,
            max(1.0, float(self.width()) - 2.0 * pad_x),
            max(1.0, float(self.height()) - pad_top),
        )

    def paintEvent(self, _event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        full = QRectF(0.0, 0.0, float(self.width()), float(self.height()))
        if full.width() <= 1.0 or full.height() <= 1.0:
            return
        clip = QPainterPath()
        clip.addRoundedRect(full, 10.0 if self.strip else 14.0, 10.0 if self.strip else 14.0)
        painter.setClipPath(clip)
        if not self.strip:
            self._paint_sky(painter, full)
        if self._landscape is None:
            return
        rect = self._plot_rect()
        self._paint_ridges(painter, rect, self._landscape)
        self._paint_now_line(painter, rect, self._landscape)
        if not self.strip:
            self._paint_peaks(painter, rect, self._landscape)
            self._paint_focus_ring(painter, full)

    def _paint_sky(self, painter: QPainter, rect: QRectF) -> None:
        gradient = QLinearGradient(0.0, rect.top(), 0.0, rect.bottom())
        alpha = 72 if self.strip else 220
        for stop, hex_color in self._theme.sky:
            color = QColor(hex_color)
            color.setAlpha(alpha)
            gradient.setColorAt(stop, color)
        painter.fillRect(rect, gradient)

    def _paint_ridges(
        self, painter: QPainter, rect: QRectF, landscape: LandscapeResult
    ) -> None:
        painter.setPen(Qt.PenStyle.NoPen)
        far_color = QColor(self._theme.peaks)
        far_color.setAlpha(140 if self.strip else 220)
        painter.setBrush(far_color)
        painter.drawPolygon(_ridge_polygon(rect, landscape.far))
        near_color = QColor(self._theme.valley)
        near_color.setAlpha(255)
        painter.setBrush(near_color)
        painter.drawPolygon(_ridge_polygon(rect, landscape.near))

    def _paint_now_line(
        self, painter: QPainter, rect: QRectF, landscape: LandscapeResult
    ) -> None:
        fraction = window_fraction(
            landscape.window_start, landscape.window_end, self._now_ms
        )
        if fraction is None:
            return
        x = rect.left() + fraction * rect.width()
        color = QColor(BRAND_SIGNAL)
        color.setAlpha(190)
        painter.setPen(QPen(color, 1.5))
        painter.drawLine(QPointF(x, rect.top()), QPointF(x, rect.bottom()))

    def _paint_peaks(
        self, painter: QPainter, rect: QRectF, landscape: LandscapeResult
    ) -> None:
        for index, peak in enumerate(landscape.peaks):
            point = _to_canvas(rect, int(peak["x"]), int(peak["y"]))
            selected = index == self._selected_peak
            radius = 6.0 if selected else 3.5
            fill = QColor(BRAND_SIGNAL) if selected else QColor(self._theme.snow)
            if not selected:
                fill.setAlpha(190)
            stroke = QColor("#ffffff") if selected else QColor(self._theme.foothills)
            painter.setPen(QPen(stroke, 2.0 if selected else 1.0))
            painter.setBrush(fill)
            painter.drawEllipse(point, radius, radius)

    def _paint_focus_ring(self, painter: QPainter, rect: QRectF) -> None:
        if not self.hasFocus():
            return
        painter.setClipping(False)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(QColor(BRAND_SIGNAL), 2.5))
        painter.drawRoundedRect(rect.adjusted(1.5, 1.5, -1.5, -1.5), 14.0, 14.0)

    def _nearest_peak_index(self, pos_x: float) -> int | None:
        if self._landscape is None or not self._landscape.peaks:
            return None
        rect = self._plot_rect()
        return min(
            range(len(self._landscape.peaks)),
            key=lambda i: abs(
                _to_canvas(rect, int(self._landscape.peaks[i]["x"]), 0).x() - pos_x
            ),
        )

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if self.strip or event.button() != Qt.MouseButton.LeftButton:
            super().mousePressEvent(event)
            return
        self.setFocus(Qt.FocusReason.MouseFocusReason)
        nearest = self._nearest_peak_index(event.position().x())
        if nearest is None:
            return
        was_selected = nearest == self._selected_peak
        self._selected_peak = nearest
        self._sync_accessible_description()
        self.update()
        self.peak_selected.emit(nearest)
        if was_selected and self._can_drill:
            self.peak_activated.emit(nearest)
        event.accept()

    def mouseDoubleClickEvent(self, event: QMouseEvent) -> None:
        if self.strip or event.button() != Qt.MouseButton.LeftButton:
            super().mouseDoubleClickEvent(event)
            return
        nearest = self._nearest_peak_index(event.position().x())
        if nearest is not None:
            self._selected_peak = nearest
            self.update()
            self.peak_selected.emit(nearest)
            if self._can_drill:
                self.peak_activated.emit(nearest)
            event.accept()

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if self.strip or self._landscape is None or not self._landscape.peaks:
            super().keyPressEvent(event)
            return
        count = len(self._landscape.peaks)
        key = event.key()
        if key in (Qt.Key.Key_Left, Qt.Key.Key_Right):
            delta = -1 if key == Qt.Key.Key_Left else 1
            current = self._selected_peak if self._selected_peak is not None else 0
            self._selected_peak = max(0, min(count - 1, current + delta))
            self._sync_accessible_description()
            self.update()
            self.peak_selected.emit(self._selected_peak)
            event.accept()
            return
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
            if self._selected_peak is not None and self._can_drill:
                self.peak_activated.emit(self._selected_peak)
                event.accept()
                return
        super().keyPressEvent(event)


__all__ = ["LandscapeCanvas"]

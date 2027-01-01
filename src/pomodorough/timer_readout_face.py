"""Compact timer readout for large text (UX round 3 DSK-12).

At large fonts the round dial and the controls do not fit the window
together. The Timer screen then shows this readout instead of the dial,
like the Apple clients do at accessibility text sizes (AccessibleDialFace):
a panel with the phase, the countdown on its departure board, the status
with the long-break dots, and a progress bar.

Every dimension is a share of the widget font, so the readout follows the
font scale. When the panel is smaller than the content's natural size, the
content scales down to the panel; a label longer than the panel shrinks to
its width.
"""

from __future__ import annotations

from dataclasses import dataclass

from PySide6.QtCore import QPointF, QRectF, QSizeF, Qt
from PySide6.QtGui import (
    QColor,
    QFont,
    QFontDatabase,
    QFontInfo,
    QFontMetricsF,
    QPainter,
    QPainterPath,
    QPalette,
    QPen,
)
from PySide6.QtWidgets import QStyle

from .font_families import MONO_FALLBACK_FAMILIES, MONO_FAMILY
from .railway_palette import (
    STEEL,
    TICKET,
    TRACK,
    control_border,
    progress_track,
    signal_accent,
)

# Font sizes as shares of the widget font, after the Apple readout: title2
# over body for the phase, and a countdown a few times the body size.
_PHASE_SCALE = 1.25
_COUNTDOWN_SCALE = 2.5
# The Apple countdown shrinks to this share before it is cut. The readout
# asks for at least this share of its natural size.
LEAST_SCALE = 0.6
# Shares of the widget font's line height.
_PADDING = 0.6
_ROW_GAP = 0.35
_BOARD_PADDING = 0.4
_BAR_HEIGHT = 0.4
_DOT_SIZE = 0.5
_DOT_COUNT = 4
# Shape styling: line widths in pixels.
_BORDER_WIDTH = 2


@dataclass(frozen=True)
class ReadoutState:
    time_text: str
    phase_text: str
    status_text: str
    progress: float
    dots: int
    task_text: str = ""


def _sized(font: QFont, scale: float) -> QFont:
    sized = QFont(font)
    if font.pointSizeF() > 0:
        sized.setPointSizeF(font.pointSizeF() * scale)
    else:
        sized.setPixelSize(max(1, round(font.pixelSize() * scale)))
    sized.setBold(True)
    return sized


def _mono_family_candidates() -> list[str]:
    candidates = [MONO_FAMILY]
    for family in MONO_FALLBACK_FAMILIES:
        if family not in candidates:
            candidates.append(family)
    return candidates


def _first_fixed_pitch_family(probe: QFont) -> str | None:
    for family in QFontDatabase.families():
        if not QFontDatabase.isFixedPitch(family):
            continue
        candidate = QFont(probe)
        candidate.setFamily(family)
        if QFontInfo(candidate).fixedPitch():
            return family
    return None


def _has_tabular_digits(font: QFont) -> bool:
    metrics = QFontMetricsF(font)
    return len({metrics.horizontalAdvance(digit) for digit in "0123456789"}) == 1


def _monospace_countdown(countdown: QFont) -> QFont:
    families = _mono_family_candidates()
    countdown.setFamilies(families)
    countdown.setStyleHint(QFont.StyleHint.Monospace)
    countdown.setFixedPitch(True)
    # Windows offscreen (QFreeTypeFontDatabase) ignores StyleHint.Monospace when
    # every named family is absent, so append an installed fixed-pitch fallback.
    if not QFontInfo(countdown).fixedPitch():
        fallback = _first_fixed_pitch_family(countdown)
        if fallback is not None and fallback not in families:
            countdown.setFamilies([*families, fallback])
    return countdown


def _countdown_font(font: QFont) -> QFont:
    """The widget's face with tabular digits, as the web countdown sets them.

    A face without tabular figures would make the countdown jitter every
    second, so it falls back to a fixed-pitch family.
    """
    countdown = _sized(font, _COUNTDOWN_SCALE)
    countdown.setFeature(QFont.Tag("tnum"), 1)
    if _has_tabular_digits(countdown):
        return countdown
    return _monospace_countdown(countdown)


class ReadoutFace:
    """Measures and paints the readout for one widget font and timer state."""

    def __init__(
        self, font: QFont, state: ReadoutState, direction: Qt.LayoutDirection
    ) -> None:
        self._state = state
        self._direction = direction
        self._line = QFontMetricsF(font).height()
        self._phase_font = _sized(font, _PHASE_SCALE)
        self._status_font = _sized(font, 1.0)
        self._countdown_font = _countdown_font(font)
        self._phase_metrics = QFontMetricsF(self._phase_font)
        self._status_metrics = QFontMetricsF(self._status_font)
        self._countdown_metrics = QFontMetricsF(self._countdown_font)
        self._board_size_cache: QSizeF | None = None
        self._row_heights_cache: list[float] | None = None

    def natural_size(self) -> QSizeF:
        """Size at which nothing shrinks. The width follows the countdown
        only, so a new status or phase label never moves the layout."""
        padding = self._line * _PADDING
        heights = self._row_heights()
        gaps = self._line * _ROW_GAP * (len(heights) - 1)
        return QSizeF(
            self._board_size().width() + 2 * padding,
            sum(heights) + gaps + 2 * padding,
        )

    def paint(self, painter: QPainter, panel: QRectF, palette: QPalette) -> None:
        if not (panel.width() > 0 and panel.height() > 0):
            return
        natural = self.natural_size()
        if not (natural.width() > 0 and natural.height() > 0):
            return
        scale = min(
            1.0, panel.width() / natural.width(), panel.height() / natural.height()
        )
        if not (scale > 0):
            return
        painter.setPen(QPen(QColor(control_border(palette)), _BORDER_WIDTH))
        painter.setBrush(palette.color(QPalette.ColorRole.AlternateBase))
        inset = _BORDER_WIDTH / 2
        painter.drawRoundedRect(panel.adjusted(inset, inset, -inset, -inset), 14, 14)
        padding = self._line * _PADDING
        painter.save()
        try:
            painter.translate(
                panel.left(),
                panel.top() + (panel.height() - natural.height() * scale) / 2,
            )
            painter.scale(scale, scale)
            content = QRectF(
                padding,
                padding,
                panel.width() / scale - 2 * padding,
                natural.height() - 2 * padding,
            )
            self._paint_rows(painter, content, palette)
        finally:
            painter.restore()

    def _board_size(self) -> QSizeF:
        if self._board_size_cache is None:
            self._board_size_cache = QSizeF(
                self._countdown_metrics.horizontalAdvance(self._state.time_text)
                + 2 * self._line * _BOARD_PADDING,
                self._countdown_metrics.height(),
            )
        return self._board_size_cache

    def _row_heights(self) -> list[float]:
        """Phase, countdown board, status with dots, optional task, progress bar."""
        if self._row_heights_cache is None:
            heights = [
                self._phase_metrics.height(),
                self._board_size().height(),
                max(self._status_metrics.height(), self._line * _DOT_SIZE),
            ]
            if self._state.task_text:
                heights.append(self._status_metrics.height())
            heights.append(self._line * _BAR_HEIGHT)
            self._row_heights_cache = heights
        return self._row_heights_cache

    def _paint_rows(self, painter: QPainter, content: QRectF, palette: QPalette) -> None:
        rows = []
        top = content.top()
        for height in self._row_heights():
            rows.append(QRectF(content.left(), top, content.width(), height))
            top += height + self._line * _ROW_GAP
        phase, board, status = rows[0], rows[1], rows[2]
        bar = rows[-1]
        ink = palette.color(QPalette.ColorRole.WindowText)
        self._paint_label(
            painter, phase, self._phase_font, self._phase_metrics, self._state.phase_text, ink
        )
        self._paint_board(painter, board)
        dots_width = self._paint_dots(painter, status, palette)
        label = status.adjusted(0, 0, -dots_width - self._line * _ROW_GAP, 0)
        self._paint_label(
            painter,
            self._visual(status, label),
            self._status_font,
            self._status_metrics,
            self._state.status_text,
            ink,
        )
        if self._state.task_text and len(rows) > 4:
            self._paint_elided_label(painter, rows[3], self._state.task_text, ink)
        self._paint_bar(painter, bar, palette)

    def _paint_elided_label(
        self, painter: QPainter, room: QRectF, text: str, ink: QColor
    ) -> None:
        elided = self._status_metrics.elidedText(
            text, Qt.TextElideMode.ElideRight, max(0.0, room.width())
        )
        painter.setFont(self._status_font)
        painter.setPen(ink)
        leading = (
            Qt.AlignmentFlag.AlignRight
            if self._direction == Qt.LayoutDirection.RightToLeft
            else Qt.AlignmentFlag.AlignLeft
        )
        painter.drawText(
            room,
            leading | Qt.AlignmentFlag.AlignVCenter | Qt.TextFlag.TextSingleLine,
            elided,
        )

    def _visual(self, row: QRectF, part: QRectF) -> QRectF:
        """part of row, mirrored in a right-to-left layout."""
        return QRectF(
            QStyle.visualRect(self._direction, row.toAlignedRect(), part.toAlignedRect())
        )

    def _paint_label(
        self,
        painter: QPainter,
        room: QRectF,
        font: QFont,
        metrics: QFontMetricsF,
        text: str,
        ink: QColor,
    ) -> None:
        base, symbol = self._split_symbol(text)
        fitted = font
        width = metrics.horizontalAdvance(text)
        if width > room.width() > 0:
            # The whole label stays readable: it shrinks instead of ending
            # in an ellipsis.
            fitted = _sized(font, room.width() / width)
        painter.setFont(fitted)
        painter.setPen(ink)
        leading = (
            Qt.AlignmentFlag.AlignRight
            if self._direction == Qt.LayoutDirection.RightToLeft
            else Qt.AlignmentFlag.AlignLeft
        )
        if not symbol:
            painter.drawText(room, leading | Qt.AlignmentFlag.AlignVCenter, text)
            return
        self._paint_symbol_label(painter, room, base, symbol, ink, leading)

    @staticmethod
    def _split_symbol(text: str) -> tuple[str, str]:
        for symbol in ("▶︎", "⏸︎", "▶", "⏸"):
            if text.endswith(" " + symbol):
                return text[: -(len(symbol) + 1)], symbol[0]
            if text == symbol:
                return "", symbol[0]
        return text, ""

    def _paint_symbol_label(
        self,
        painter: QPainter,
        room: QRectF,
        base: str,
        symbol: str,
        ink: QColor,
        leading: Qt.AlignmentFlag,
    ) -> None:
        fm = painter.fontMetrics()
        glyph_h = max(4.0, fm.ascent() * 0.72)
        glyph_w = glyph_h * (0.85 if symbol == "▶" else 0.78)
        gap = max(2.0, glyph_h * 0.4) if base else 0.0
        text_w = fm.horizontalAdvance(base) if base else 0.0
        if self._direction == Qt.LayoutDirection.RightToLeft:
            text_rect = QRectF(room.right() - text_w, room.top(), text_w, room.height())
            glyph_x = text_rect.left() - gap - glyph_w
        else:
            text_rect = QRectF(room.left(), room.top(), text_w, room.height())
            glyph_x = text_rect.right() + gap
        if base:
            painter.drawText(text_rect, leading | Qt.AlignmentFlag.AlignVCenter, base)
        box = QRectF(glyph_x, room.center().y() - glyph_h / 2, glyph_w, glyph_h)
        painter.save()
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(ink)
        if symbol == "▶":
            path = QPainterPath()
            path.moveTo(box.left(), box.top())
            path.lineTo(box.right(), box.center().y())
            path.lineTo(box.left(), box.bottom())
            path.closeSubpath()
            painter.drawPath(path)
        else:
            bar_w = max(1.5, box.width() * 0.34)
            painter.drawRoundedRect(
                QRectF(box.left(), box.top(), bar_w, box.height()), 1.0, 1.0
            )
            painter.drawRoundedRect(
                QRectF(box.right() - bar_w, box.top(), bar_w, box.height()), 1.0, 1.0
            )
        painter.restore()

    def _paint_board(self, painter: QPainter, row: QRectF) -> None:
        size = self._board_size()
        board = self._visual(row, QRectF(row.topLeft(), size))
        # The compact departure board uses a track-black panel with
        # ticket-gold digits in both OS themes.
        painter.setPen(QPen(QColor(STEEL), _BORDER_WIDTH))
        painter.setBrush(QColor(TRACK))
        painter.drawRoundedRect(board, 9, 9)
        painter.setFont(self._countdown_font)
        painter.setPen(QColor(TICKET))
        painter.drawText(board, Qt.AlignmentFlag.AlignCenter, self._state.time_text)

    def _paint_dots(self, painter: QPainter, row: QRectF, palette: QPalette) -> float:
        """Paint the long-break dots at the trailing end; return their width."""
        size = self._line * _DOT_SIZE
        step = size * 1.5
        width = step * (_DOT_COUNT - 1) + size
        strip = self._visual(row, QRectF(row.right() - width, row.top(), width, row.height()))
        filled = palette.color(QPalette.ColorRole.Text)
        empty = palette.color(QPalette.ColorRole.Base)
        painter.setPen(QPen(palette.color(QPalette.ColorRole.WindowText), _BORDER_WIDTH))
        for index in range(_DOT_COUNT):
            position = index
            if self._direction == Qt.LayoutDirection.RightToLeft:
                position = _DOT_COUNT - 1 - index
            center = QPointF(strip.left() + size / 2 + position * step, strip.center().y())
            painter.setBrush(filled if index < self._state.dots else empty)
            painter.drawEllipse(center, size / 2, size / 2)
        return width

    def _paint_bar(self, painter: QPainter, row: QRectF, palette: QPalette) -> None:
        accent = QColor(signal_accent(palette))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(progress_track(palette, accent))
        painter.drawRect(row)
        done = QRectF(row.left(), row.top(), row.width() * self._state.progress, row.height())
        painter.setBrush(accent)
        painter.drawRect(self._visual(row, done))

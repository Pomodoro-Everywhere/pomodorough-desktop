from __future__ import annotations

import math
from dataclasses import dataclass, replace
from typing import Any

from PySide6.QtCore import QEasingCurve, QEvent, QPointF, QRectF, QSize, QSizeF, Qt, QVariantAnimation
from PySide6.QtGui import (
    QColor,
    QFont,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QPolygonF,
    QRadialGradient,
)
from PySide6.QtWidgets import QSizePolicy, QStyle, QWidget

from .dial_celebration import paint_earned_dot
from .localization import Strings
from .railway_palette import (
    PLATFORM,
    PLATFORM_DEEP,
    PORCELAIN,
    SIGNAL_DEEP,
    STEEL,
    TICKET,
    TRACK,
    contrast_ratio,
    signal_accent,
)
from .timer_readout_face import LEAST_SCALE, ReadoutFace, ReadoutState

_DAYLIGHT_STOPS: tuple[tuple[float, str], ...] = (
    (0.0, "#4daff9"),
    (0.42, "#a3e2ff"),
    (0.77, "#fff5cd"),
)
_DUSK_STOPS: tuple[tuple[float, str], ...] = (
    (0.0, "#b6b9ff"),
    (0.42, "#ffc4b2"),
    (0.77, "#ffe7b5"),
)
_VALLEY_RIDGE: tuple[tuple[float, float], ...] = (
    (0, 75), (17, 62), (21, 67), (25, 66), (40, 78), (54, 80), (69, 73),
    (80, 65), (84, 67), (93, 60), (100, 64), (100, 100), (0, 100),
)
_FOOTHILLS_RIDGE: tuple[tuple[float, float], ...] = (
    (0, 71), (9, 66), (21, 73), (25, 72), (37, 80), (49, 83), (63, 79),
    (68, 80), (84, 70), (89, 71), (100, 64), (100, 100), (0, 100),
)
_VALLEY_POLYGON = QPolygonF([QPointF(x, y) for x, y in _VALLEY_RIDGE])
_FOOTHILLS_POLYGON = QPolygonF([QPointF(x, y) for x, y in _FOOTHILLS_RIDGE])


def _blend_rgba(first: QColor, second: QColor, share: float) -> QColor:
    clamped = max(0.0, min(1.0, share))
    return QColor.fromRgbF(
        first.redF() + (second.redF() - first.redF()) * clamped,
        first.greenF() + (second.greenF() - first.greenF()) * clamped,
        first.blueF() + (second.blueF() - first.blueF()) * clamped,
        first.alphaF() + (second.alphaF() - first.alphaF()) * clamped,
    )


def _gradient_color(stops: tuple[tuple[float, str], ...], offset: float) -> QColor:
    if offset <= stops[0][0]:
        return QColor(stops[0][1])
    for (start, start_hex), (end, end_hex) in zip(stops, stops[1:]):
        if offset <= end:
            span = end - start
            share = (offset - start) / span if span > 0 else 0.0
            return _blend_rgba(QColor(start_hex), QColor(end_hex), share)
    return QColor(stops[-1][1])


def _focus_backdrop_at(x_pct: float, y_pct: float, dusk: bool) -> QColor:
    point = QPointF(x_pct, y_pct)
    if _FOOTHILLS_POLYGON.containsPoint(point, Qt.FillRule.OddEvenFill):
        return QColor("#174562")
    if _VALLEY_POLYGON.containsPoint(point, Qt.FillRule.OddEvenFill):
        return QColor("#317786")
    return _gradient_color(_DUSK_STOPS if dusk else _DAYLIGHT_STOPS, y_pct / 100.0)


def _focus_tick_color(x_pct: float, y_pct: float, dusk: bool) -> QColor:
    backdrop = _focus_backdrop_at(x_pct, y_pct, dusk)
    return max(
        (QColor(PLATFORM_DEEP), QColor(PORCELAIN)),
        key=lambda ink: contrast_ratio(ink, backdrop),
    )


@dataclass(frozen=True)
class _ClockGeometry:
    side: float
    dial: QRectF
    center: QPointF
    radius: float

    @classmethod
    def for_widget(cls, widget: QWidget) -> _ClockGeometry:
        side = min(widget.width(), widget.height()) * 0.96
        dial = QRectF(
            (widget.width() - side) / 2,
            (widget.height() - side) / 2,
            side,
            side,
        )
        return cls(side, dial, dial.center(), side / 2)

    def arc_rect(self) -> QRectF:
        inset = self.radius * 0.027
        return self.dial.adjusted(inset, inset, -inset, -inset)

    def display_board(self) -> QRectF:
        return QRectF(
            self.center.x() - self.radius * 0.79,
            self.center.y() - self.radius * 0.27,
            self.radius * 1.58,
            self.radius * 0.54,
        )


def ceiling_minutes(planned_ms: int | None) -> int:
    """One tick per ceiling minute of the displayed timer, like Apple Dial."""
    try:
        value = int(planned_ms)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 25
    return max(1, (max(1, value) + 59_999) // 60_000)


@dataclass(frozen=True)
class _SkyHandoff:
    previous_phase: str
    previous_progress: float
    fraction: float
    rewinding: bool = False
    previous_ticks: int = 25
    previous_arc: float = 0.0


def _sky_orbit(position: float, visibility: float, *, departing: bool) -> tuple[float, float, float]:
    """Rotate the light's center around the dial while keeping the crescent upright."""
    x, height = 16 * position, 34 - 4 * position ** 2
    radius = math.hypot(x, height)
    start = math.atan2(x, height)
    edge = math.radians(70 if departing else -70)
    # Overlap the two arcs at twilight. Fade only on the outer half of each arc.
    travel = min(1.0, (1 - visibility) / 0.52)
    angle = start + (edge - start) * travel
    fade = max(0.0, 2 * travel - 1)
    opacity = 1 - fade * fade * (3 - 2 * fade)
    return 50 + radius * math.sin(angle), 50 - radius * math.cos(angle), opacity


class _ClockRenderer:
    def __init__(
        self,
        painter: QPainter,
        geometry: _ClockGeometry,
        *,
        time_text: str,
        phase_text: str,
        phase_id: str = "focus",
        status_text: str,
        progress: float,
        tick_count: int = 25,
        dots: int = 0,
        dusk: bool = False,
    ) -> None:
        self.dusk = dusk
        self.painter = painter
        self.geometry = geometry
        self.time_text = time_text
        self.phase_id = phase_id
        self.daylight_ink = phase_id == "focus"
        self.night = float(not self.daylight_ink)
        self.twilight = 0.0
        self.phase_text = phase_text
        self.status_text = status_text
        self.progress = progress
        self.tick_count = max(1, int(tick_count))
        self.dots = max(0, min(4, int(dots)))

    def _has_drawable_size(self) -> bool:
        dial = self.geometry.dial
        dims = (self.geometry.side, dial.width(), dial.height())
        return all(math.isfinite(value) and value > 0 for value in dims)

    def _display_board(self) -> QRectF:
        board = self.geometry.display_board()
        if self.status_text:
            board.translate(0, -self.geometry.radius * 0.08)
        return board

    def paint(self, *, background: QPixmap | None = None, handoff: _SkyHandoff | None = None) -> None:
        if not self._has_drawable_size():
            return
        outgoing = None
        if handoff and background is not None:
            outgoing = self._paint_handoff(background, handoff)
        elif background is not None:
            self.painter.drawPixmap(0, 0, background)
            self._paint_phase()
        else:
            self.paint_static_background()
            self._paint_phase()
        self._paint_sunrise()
        self._paint_progress_track()
        if outgoing and handoff:
            outgoing._paint_scale(1 - handoff.fraction)
            self._paint_scale(handoff.fraction)
        else:
            self._paint_scale(1.0)
        board = self._display_board()
        self._paint_backlight(board)
        self._paint_display(board)
        self._paint_labels(board)
        self._paint_dots()

    def _paint_handoff(self, _background: QPixmap, handoff: _SkyHandoff) -> _ClockRenderer:
        outgoing = _ClockRenderer(
            self.painter, self.geometry, time_text="", phase_text="", status_text="",
            phase_id=handoff.previous_phase, progress=handoff.previous_arc, dusk=self.dusk,
            tick_count=handoff.previous_ticks,
        )
        self.night = handoff.fraction if outgoing.daylight_ink else 1 - handoff.fraction
        # A continuous ink blend would disappear against the sky at twilight.
        self.twilight = 1 - abs(2 * handoff.fraction - 1)
        if handoff.fraction < 0.5:
            self.daylight_ink = outgoing.daylight_ink
        twilight = math.sin(self.night * math.pi)
        outgoing._paint_sky()
        self.painter.save()
        self.painter.setOpacity(handoff.fraction)
        self._paint_sky()
        self.painter.restore()
        tint = self._paint_blue_hour(twilight)
        outgoing._paint_phase(
            1 - handoff.fraction, handoff.previous_progress,
            departing=not handoff.rewinding, twilight=twilight,
        )
        self._paint_phase(handoff.fraction, departing=handoff.rewinding, twilight=twilight)
        outgoing._paint_clipped_mountains(1.0, twilight, tint)
        self._paint_clipped_mountains(handoff.fraction, twilight, tint)
        return outgoing

    def paint_static_background(self) -> None:
        if not self._has_drawable_size():
            return
        self._paint_face()

    def _ink(self, night: str) -> QColor:
        if self.daylight_ink:
            return _blend_rgba(QColor(PLATFORM_DEEP), QColor('black'), self.twilight)
        return _blend_rgba(QColor(night), QColor("white"), self.twilight)

    def _paint_dots(self) -> None:
        radius = self.geometry.radius
        center = self.geometry.center
        dot_radius = radius * 0.019
        ink = self._ink(TICKET)
        device = self.painter.device()
        celebration = device.celebration_time if isinstance(device, ClockWidget) else None
        for index in range(4):
            x = center.x() + (index - 1.5) * radius * 0.1
            point = QPointF(x, center.y() + radius * (0.39 if self.status_text else 0.34))
            if index == self.dots - 1 and celebration is not None:
                paint_earned_dot(self.painter, point, dot_radius, ink, celebration, finale=self.dots == 4)
                continue
            self.painter.setPen(QPen(ink, radius * 0.007))
            self.painter.setBrush(ink if index < self.dots else Qt.BrushStyle.NoBrush)
            self.painter.drawEllipse(point, dot_radius, dot_radius)

    def _paint_sky(self) -> None:
        dial = self.geometry.dial
        painter = self.painter
        painter.save()
        clip = QPainterPath()
        clip.addEllipse(dial)
        painter.setClipPath(clip)
        painter.translate(dial.topLeft())
        painter.scale(dial.width() / 100, dial.height() / 100)
        sky = QLinearGradient(0, 0, 0, 100)
        if self.phase_id == "focus":
            for stop, color in (_DUSK_STOPS if self.dusk else _DAYLIGHT_STOPS):
                sky.setColorAt(stop, QColor(color))
        elif self.phase_id == "short_break":
            sky.setColorAt(0, QColor("#0c233c"))
            sky.setColorAt(0.56, QColor("#16394f"))
            sky.setColorAt(1, QColor("#198b94"))
        else:
            sky.setColorAt(0, QColor(PLATFORM_DEEP))
            sky.setColorAt(0.56, QColor(PLATFORM))
            sky.setColorAt(1, QColor("#674da6"))
        painter.fillRect(QRectF(0, 0, 100, 100), sky)
        painter.restore()

    def _paint_blue_hour(self, twilight: float) -> QColor:
        if self.daylight_ink:
            mid = _blend_rgba(QColor("#6fa5cc"), QColor("#4c81ab"), min(1.0, self.night * 2.0))
            alpha = twilight ** 1.05
        else:
            mid = _blend_rgba(QColor("#3f6f98"), QColor("#1c405e"), max(0.0, (self.night - 0.5) * 2.0))
            alpha = twilight ** 0.85
        if alpha <= 0.001:
            return mid
        dial = self.geometry.dial
        painter = self.painter
        painter.save()
        clip = QPainterPath()
        clip.addEllipse(dial)
        painter.setClipPath(clip)
        painter.translate(dial.topLeft())
        painter.scale(dial.width() / 100, dial.height() / 100)
        sky = QLinearGradient(0, 0, 0, 100)
        top = _blend_rgba(mid, QColor("#163a5f"), 0.22)
        horizon = _blend_rgba(mid, QColor("#e39b78"), 0.42 * twilight * twilight)
        for stop, color in ((0.0, top), (0.24, mid), (0.74, mid), (1.0, horizon)):
            tint = QColor(color)
            tint.setAlphaF(min(1.0, alpha))
            sky.setColorAt(stop, tint)
        painter.fillRect(QRectF(0, 0, 100, 100), sky)
        painter.restore()
        return mid

    def _paint_clipped_mountains(
        self, opacity: float, twilight: float = 0.0, tint: QColor | None = None,
    ) -> None:
        dial = self.geometry.dial
        painter = self.painter
        painter.save()
        painter.setOpacity(opacity)
        clip = QPainterPath()
        clip.addEllipse(dial)
        painter.setClipPath(clip)
        painter.translate(dial.topLeft())
        painter.scale(dial.width() / 100, dial.height() / 100)
        painter.setPen(Qt.PenStyle.NoPen)
        self._paint_mountains(self._light(), twilight, tint)
        painter.restore()

    def _paint_face(self) -> None:
        self._paint_sky()
        self._paint_clipped_mountains(1.0)

    def _light(self) -> QColor:
        return QColor({"short_break": "#a8e7d7", "long_break": TICKET}.get(self.phase_id, "#fff6b0"))

    def _paint_stars(self, night: float, x_light: float, y_light: float, visibility: float) -> None:
        painter = self.painter
        painter.save()
        painter.setBrush(QColor(PORCELAIN))
        for x, y, radius in (
            (26, 20, 0.43), (34, 15, 0.32), (38, 18, 0.5), (47, 12, 0.27),
            (59, 16, 0.26), (67, 21, 0.5), (74, 18, 0.35), (55, 22, 0.25),
        ):
            distance = math.hypot(x_light - x, y_light - y)
            clearance = max(0.0, min(1.0, (distance - 7) / 6))
            painter.setOpacity(visibility * clearance * night ** (0.5 / radius) * 0.9)
            painter.drawEllipse(QPointF(x, y), radius, radius)
        painter.restore()

    def _effective_progress(self) -> float:
        widget = self.painter.device()
        if isinstance(widget, ClockWidget) and widget._can_animate_dial():
            return widget.sky_progress
        return 0.5

    def _paint_phase(
        self,
        visibility: float = 1.0,
        progress: float | None = None,
        *,
        departing: bool = False,
        twilight: float = 0.0,
    ) -> None:
        dial = self.geometry.dial
        painter = self.painter
        if progress is None:
            progress = self._effective_progress()
        position = progress * 2 - 1
        x, y, light = _sky_orbit(position, visibility, departing=departing)
        focus = self.phase_id == "focus"
        night = 0 if focus else 1 - 0.45 * position ** 2
        painter.save()
        clip = QPainterPath()
        clip.addEllipse(dial)
        painter.setClipPath(clip)
        painter.translate(dial.topLeft())
        painter.scale(dial.width() / 100, dial.height() / 100)
        painter.setPen(Qt.PenStyle.NoPen)
        if focus:
            self._paint_clouds(visibility * (1 - twilight) ** 1.5)
        else:
            self._paint_stars(night, x, y, visibility)
        painter.setOpacity(light)
        painter.translate(x, y)
        halo_scale = (1 - twilight) ** 2
        self._paint_glow(30, (0.28 + 0.32 * progress if focus else 0.22 + 0.14 * night) * halo_scale)
        self._paint_glow(13, 0.38 * halo_scale)
        self._paint_symbol()
        painter.restore()

    def _paint_clouds(self, visibility: float) -> None:
        painter = self.painter
        painter.save()
        painter.setBrush(QColor("white"))
        west = QPainterPath(QPointF(7, 29))
        west.quadTo(8, 26, 13, 26)
        west.cubicTo(14, 20, 22, 20, 23, 26)
        west.quadTo(28, 25, 30, 29)
        painter.setOpacity(0.85 * visibility)
        painter.drawPath(west)
        east = QPainterPath(QPointF(72, 33))
        east.quadTo(74, 29, 78, 30)
        east.cubicTo(80, 22, 89, 24, 90, 30)
        east.quadTo(95, 29, 97, 33)
        painter.setOpacity(0.70 * visibility)
        painter.drawPath(east)
        painter.restore()

    def _paint_glow(self, radius: float, intensity: float) -> None:
        halo = QRadialGradient(QPointF(), radius)
        glow = self._light()
        glow.setAlphaF(intensity)
        halo.setColorAt(0, glow)
        glow.setAlpha(0)
        halo.setColorAt(1, glow)
        self.painter.setBrush(halo)
        self.painter.drawEllipse(QPointF(), radius, radius)

    def _paint_symbol(self) -> None:
        painter = self.painter
        light = self._light()
        painter.setBrush(light)
        if self.phase_id != "focus":
            moon = QPainterPath(QPointF(1, -4))
            moon.cubicTo(-6, -5, -6, 5, 1, 4)
            moon.quadTo(4, 3, 4, 1)
            moon.cubicTo(1, 3, -2, -1, 1, -4)
            painter.drawPath(moon)
        else:
            sun = QLinearGradient(0, -4, 0, 4)
            sun.setColorAt(0, QColor("#fffbd2"))
            sun.setColorAt(1, QColor("#ffb121"))
            painter.setBrush(sun)
            painter.drawEllipse(QPointF(), 4.6, 4.6)

    def _paint_mountains(
        self, light: QColor, twilight: float = 0.0, tint: QColor | None = None,
    ) -> None:
        if self.phase_id == "focus":
            snow, alpha, peaks, valley, foothills = QColor("white"), 0.94, QColor("#6798b7"), QColor("#317786"), QColor("#174562")
        else:
            snow, alpha, peaks, valley, foothills = QColor(light), 0.65, QColor("#30496a"), QColor("#1e3556"), QColor(PLATFORM_DEEP)
        snow.setAlphaF(alpha)
        if twilight > 0 and tint is not None:
            snow = _blend_rgba(snow, tint, twilight * 0.95)
            peaks = _blend_rgba(peaks, tint, twilight * 0.78)
            valley = _blend_rgba(valley, tint, twilight * 0.78)
        for color, ridge in (
            (peaks, [
                (0, 67), (10, 55), (18, 64), (24, 61), (37, 78), (41, 77), (50, 80),
                (61, 76), (66, 77), (76, 60), (80, 62), (89, 53), (100, 68), (100, 100),
                (0, 100),
            ]),
            (snow, [
                (10, 55), (18, 64), (12, 60), (12, 62), (9, 58), (6, 60),
            ]),
            (snow, [
                (89, 53), (94, 60), (89, 56), (87, 61), (86, 59), (80, 62),
            ]),
            (valley, _VALLEY_RIDGE),
            (foothills, _FOOTHILLS_RIDGE),
        ):
            self.painter.setBrush(color)
            self.painter.drawPolygon(QPolygonF([QPointF(x, y) for x, y in ridge]))

    def _tick_color(self, tick: int, inner_frac: float) -> QColor:
        angle = math.radians(tick * 360.0 / self.tick_count)
        mid_radius = (0.91 + inner_frac) * 25.0
        x_pct = 50.0 + mid_radius * math.sin(angle)
        y_pct = 50.0 - mid_radius * math.cos(angle)
        return _focus_tick_color(x_pct, y_pct, self.dusk)

    def _paint_ticks(self) -> None:
        radius = self.geometry.radius
        stroke = self.geometry.side * 0.004
        focus = self.phase_id == "focus"
        self.painter.save()
        self.painter.translate(self.geometry.center)
        step_deg = 360.0 / self.tick_count
        for tick in range(self.tick_count):
            inner_frac = 0.84 if tick % 5 == 0 else 0.88
            color = (
                self._tick_color(tick, inner_frac)
                if focus
                else QColor(STEEL)
            )
            self.painter.setPen(QPen(color, stroke))
            self.painter.drawLine(
                QPointF(0, -radius * 0.91), QPointF(0, -radius * inner_frac)
            )
            self.painter.rotate(step_deg)
        self.painter.restore()

    def _paint_progress_track(self) -> None:
        arc = self.geometry.arc_rect()
        stroke = self.geometry.side * 0.023
        self.painter.setBrush(Qt.BrushStyle.NoBrush)
        self.painter.setPen(QPen(QColor(TRACK), stroke))
        self.painter.drawEllipse(arc)

    def _paint_progress_arc(self) -> None:
        arc = self.geometry.arc_rect()
        stroke = self.geometry.side * 0.023
        self.painter.setBrush(Qt.BrushStyle.NoBrush)
        accent = {"short_break": "#a8d9cb", "long_break": TICKET}.get(self.phase_id, SIGNAL_DEEP)
        self.painter.setPen(QPen(QColor(accent), stroke, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        self.painter.drawArc(arc, 90 * 16, -round(self.progress * 360 * 16))
        angle = math.radians(self.progress * 360 - 90)
        tip = self.geometry.center + QPointF(math.cos(angle), math.sin(angle)) * (arc.width() / 2)
        self.painter.setPen(Qt.PenStyle.NoPen)
        self.painter.setBrush(QColor(TICKET))
        self.painter.drawEllipse(tip, stroke / 2, stroke / 2)

    def _paint_scale(self, opacity: float) -> None:
        self.painter.save()
        self.painter.setOpacity(opacity)
        self._paint_ticks()
        self._paint_progress_arc()
        self.painter.restore()

    def _paint_sunrise(self) -> None:
        light = getattr(self.painter.device(), "sunrise", 0.0)
        if not light:
            return
        radius = self.geometry.radius
        # Keep the warm horizon below the cycle dots, even at peak brightness.
        fill = QRadialGradient(QPointF(), 1)
        fill.setColorAt(0, QColor(255, 229, 157, round(108 * light)))
        fill.setColorAt(1, QColor(255, 150, 65, 0))
        self.painter.save()
        self.painter.translate(self.geometry.center + QPointF((self.dots - 2.5) * 0.1, 0.65) * radius)
        self.painter.scale(radius * 0.60, radius * 0.23)
        self.painter.setPen(Qt.PenStyle.NoPen)
        self.painter.setBrush(fill)
        self.painter.drawEllipse(QPointF(), 1, 1)
        self.painter.restore()

    def _time_layout(self, board: QRectF) -> tuple[QRectF, QFont]:
        if getattr(self.painter.device(), "immersive", False):
            board = board.adjusted(
                -board.width() * 0.035, -board.height() * 0.035,
                board.width() * 0.035, board.height() * 0.035,
            )
        font = QFont(self.painter.font())
        font.setWeight(QFont.Weight.Bold)
        font.setPixelSize(max(1, round(self.geometry.side * 0.28)))
        font.setLetterSpacing(QFont.SpacingType.PercentageSpacing, 95)
        self.painter.setFont(font)
        metrics = self.painter.fontMetrics()
        scale = min(
            1.0,
            board.width() / max(1, metrics.horizontalAdvance(self.time_text)),
            board.height() / max(1, metrics.height()),
        )
        font.setPixelSize(max(1, int(font.pixelSize() * scale)))
        self.painter.setFont(font)
        return board, font

    def _label_entries(self, board: QRectF) -> list[tuple[QRectF, QFont, str]]:
        radius = self.geometry.radius
        entries: list[tuple[QRectF, QFont, str]] = []
        for text, offset in ((self.phase_text, -0.32), (self.status_text, 0.32)):
            if not text:
                continue
            font = QFont(self.painter.font())
            font.setLetterSpacing(QFont.SpacingType.PercentageSpacing, 110)
            rect = QRectF(0, 0, board.width() * 0.8, radius * 0.18)
            rect.moveCenter(board.center() + QPointF(0, radius * offset))
            font.setPixelSize(max(1, round(self.geometry.side * 0.046)))
            self.painter.setFont(font)
            width = self.painter.fontMetrics().horizontalAdvance(text)
            if width > 0 and width > rect.width():
                font.setPixelSize(max(1, int(font.pixelSize() * rect.width() / width)))
                self.painter.setFont(font)
            entries.append((rect, font, text))
        return entries

    def _paint_display(self, board: QRectF | None = None) -> None:
        board = self._display_board() if board is None else board
        target, _ = self._time_layout(board)
        self.painter.setPen(self._ink(TICKET))
        self.painter.drawText(target, Qt.AlignmentFlag.AlignCenter, self.time_text)

    def _paint_labels(self, board: QRectF | None = None) -> None:
        board = self._display_board() if board is None else board
        self.painter.setPen(self._ink(PORCELAIN))
        for rect, font, text in self._label_entries(board):
            self.painter.setFont(font)
            self.painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, text)

    def _backlight_boxes(self, board: QRectF) -> list[QRectF]:
        painter = self.painter
        painter.save()
        target, _ = self._time_layout(board)
        boxes = [painter.boundingRect(target, Qt.AlignmentFlag.AlignCenter, self.time_text)]
        for rect, font, text in self._label_entries(board):
            painter.setFont(font)
            boxes.append(painter.boundingRect(rect, Qt.AlignmentFlag.AlignCenter, text))
        painter.restore()
        radius = self.geometry.radius
        center = self.geometry.center
        dots_y = center.y() + radius * (0.39 if self.status_text else 0.34)
        dot_r = radius * 0.019
        boxes.append(QRectF(center.x() - 1.5 * radius * 0.1 - dot_r, dots_y - dot_r, 3.0 * radius * 0.1 + 2 * dot_r, 2 * dot_r))
        return boxes

    def _touches_snow(self, box: QRectF) -> bool:
        dial = self.geometry.dial
        side = self.geometry.side
        return (
            box.bottom() > dial.top() + side * 0.53
            and (box.left() < dial.left() + side * 0.14 or box.right() > dial.left() + side * 0.86)
        )

    def _paint_backlight(self, board: QRectF) -> None:
        # The sky and blue-hour twilight gradient keep normal readouts readable
        # without any blob behind the digits. Only a wide night readout that
        # reaches the moonlit snow peaks gets a soft edge fade at those peaks.
        if self.night < 0.999:
            return
        boxes = [box for box in self._backlight_boxes(board) if self._touches_snow(box)]
        if not boxes:
            return
        blur = 0.055 * self.geometry.side
        glow = QRadialGradient(QPointF(), 1)
        for stop, weight in ((0.0, 0.82), (0.62, 0.78), (0.86, 0.42), (1.0, 0.0)):
            tint = QColor(PLATFORM_DEEP)
            tint.setAlphaF(weight)
            glow.setColorAt(stop, tint)
        painter = self.painter
        painter.save()
        clip = QPainterPath()
        clip.addEllipse(self.geometry.dial)
        painter.setClipPath(clip)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(glow)
        for box in boxes:
            painter.save()
            painter.translate(box.center())
            painter.scale(box.width() * 0.72 + blur * 1.35, box.height() * 0.76 + blur * 1.35)
            painter.drawEllipse(QPointF(), 1, 1)
            painter.restore()
        painter.restore()


class ClockWidget(QWidget):
    def __init__(self, strings: Strings | None = None) -> None:
        super().__init__()
        self.strings = strings or Strings()
        self.dusk = False
        self.phase_id = "focus"
        self.time_text = "25:00"
        self.phase_text = self.strings.text("phase.focus").upper()
        self.status_text = self.strings.text("status.rail.idle")
        self.immersive = False
        self.sunrise = 0.0
        self._light = QVariantAnimation(self)
        self._light.setDuration(1500)
        self._light.setStartValue(0.0)
        self._light.setKeyValueAt(0.35, 1.0)
        self._light.setEndValue(0.0)
        self._light.valueChanged.connect(self._sunrise_frame)
        self._previous_sky = _SkyHandoff("focus", 0.5, 0.0)
        self.sky_progress = 0.5
        self._rewinding_sky = False
        self._sky_fade = QVariantAnimation(self)
        self._sky_fade.setDuration(1200)
        self._sky_fade.setStartValue(0.0)
        self._sky_fade.setEndValue(1.0)
        self._sky_fade.setEasingCurve(QEasingCurve.Type.InOutSine)
        self._sky_fade.valueChanged.connect(lambda _: self.update())
        self.progress = 0.0
        self.tick_count = 25
        self.dots = 0
        self.setAccessibleName(self.strings.text("status.timer_accessible"))
        # Med: keyboard/screen-reader reachable; Tab focuses the dial and
        # assistive tech announces name + description.
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._compact_readout = False
        self._natural_size_cache: tuple[QFont, str, QSizeF] | None = None
        self._accessible_desc_key: tuple[Any, ...] | None = None
        self._visual_state_key: tuple[Any, ...] | None = None
        self._dial_bg_cache: tuple[tuple[int, int, float, str, bool], QPixmap] | None = None
        self.setMinimumSize(self.round_minimum())
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

    @staticmethod
    def round_minimum() -> QSize:
        """Least size at which the round dial stays readable."""
        return QSize(170, 150)

    @property
    def compact_readout(self) -> bool:
        return self._compact_readout

    def set_compact_readout(self, compact: bool) -> None:
        """DSK-12: show the compact readout instead of the round dial.

        The readout asks for its content's size, so it takes no more of
        the page than the font needs.
        """
        if compact == self._compact_readout:
            return
        self._compact_readout = compact
        self._stop_dial_motion()
        grow = QSizePolicy.Policy.Preferred if compact else QSizePolicy.Policy.Expanding
        self.setMinimumSize(QSize(0, 0) if compact else self.round_minimum())
        self.setSizePolicy(grow, grow)
        self.updateGeometry()
        self.update()

    def _natural_readout_size(self) -> QSizeF:
        font = self.font()
        cached = self._natural_size_cache
        if cached is not None and cached[0] == font and cached[1] == self.time_text:
            return QSizeF(cached[2])
        natural = self._readout_face().natural_size()
        self._natural_size_cache = (QFont(font), self.time_text, QSizeF(natural))
        return natural

    def sizeHint(self) -> QSize:
        if self._compact_readout:
            return self._natural_readout_size().toSize()
        return QSize(360, 360)

    def minimumSizeHint(self) -> QSize:
        if self._compact_readout:
            return self.readout_minimum()
        return super().minimumSizeHint()

    def readout_minimum(self) -> QSize:
        """Least size of the compact readout at this font."""
        return (self._natural_readout_size() * LEAST_SCALE).toSize()

    def changeEvent(self, event: QEvent) -> None:
        super().changeEvent(event)
        if event.type() in (
            QEvent.Type.FontChange,
            QEvent.Type.ApplicationFontChange,
            QEvent.Type.StyleChange,
        ):
            self._natural_size_cache = None
            if not self._can_animate_dial():
                self._stop_dial_motion()
            # The readout's size follows the font.
            self.updateGeometry()

    def _visible_status(self) -> str:
        return "" if self.status_text.upper() == self.strings.text("status.rail.idle").upper() else self.status_text

    def _readout_face(self) -> ReadoutFace:
        state = ReadoutState(
            self.time_text, self.phase_text, self._visible_status(), self.progress, self.dots
        )
        return ReadoutFace(self.font(), state, self.layoutDirection())

    def _update_accessible_description(
        self,
        time_text: str,
        phase: str,
        status: str,
        dots: int,
        ended: bool,
    ) -> None:
        desc_key = (time_text, phase, status, dots, ended)
        if desc_key == self._accessible_desc_key:
            return
        self._accessible_desc_key = desc_key
        description = self.strings.text(
            # After a session ends the clock shows the next one at rest,
            # so its time is not what remains of a running session.
            "status.timer_description_ended" if ended else "status.timer_description",
            phase=phase.title(),
            time=time_text,
            status=status.lower(),
        )
        self.setAccessibleDescription(
            self.strings.text(
                "status.timer_description_with_progress",
                description=description,
                progress=self.strings.text("status.pomodoro_progress_value", count=dots)
                + ". " + self.strings.plural("timer.until_break", 4 - dots % 4),
            )
        )

    def _sunrise_frame(self, value: float) -> None:
        self.sunrise = value
        self.update()

    def _can_animate_dial(self) -> bool:
        return (
            not self._compact_readout and self.isVisible()
            and bool(self.style().styleHint(QStyle.StyleHint.SH_Widget_Animate))
        )

    def _stop_dial_motion(self) -> None:
        self._sky_fade.stop()
        self._light.stop()
        self.sunrise = 0.0

    @property
    def celebration_time(self) -> float | None:
        if self._light.state() == QVariantAnimation.State.Running:
            return self._light.currentTime() / self._light.duration()
        return None

    def celebrate_focus(self) -> None:
        if self.dots and self._can_animate_dial():
            self._light.start()

    def hideEvent(self, event: Any) -> None:
        self._stop_dial_motion()
        super().hideEvent(event)

    def _animate_dial(self, phase_id: str, dots: int) -> None:
        if self._visual_state_key is None or not self._can_animate_dial():
            self._stop_dial_motion()
            return
        if self.dots != dots:
            self._light.stop()
            self.sunrise = 0.0
        if (phase_id == "focus") != (self.phase_id == "focus"):
            self._change_sky()

    def _change_sky(self) -> None:
        start = 0
        interrupted = self._sky_fade.state() == QVariantAnimation.State.Running
        # Undo a partially completed switch without teleporting either light across the dial.
        self._rewinding_sky = interrupted and not self._rewinding_sky
        if interrupted:
            start = self._sky_fade.duration() - self._sky_fade.currentTime()
            self._sky_fade.stop()
        self._previous_sky = _SkyHandoff(
            self.phase_id, self.sky_progress, 0.0, self._rewinding_sky,
            previous_ticks=self.tick_count, previous_arc=self.progress,
        )
        self._sky_fade.start()
        self._sky_fade.setCurrentTime(start)

    def set_state(
        self,
        time_text: str,
        phase: str,
        status: str,
        progress: float,
        tick_count: int = 25,
        dots: int = 0,
        *,
        phase_id: str = "focus",
        ended: bool = False,
    ) -> None:
        self._animate_dial(phase_id, dots)
        digits_changed = len(time_text) != len(self.time_text)
        self.time_text = time_text
        self.phase_id = phase_id
        self.phase_text = phase.upper()
        self.status_text = status.upper()
        self.progress = max(0.0, min(1.0, progress))
        # A completed timer previews the next interval. Land at its starting point
        # so an automatic break can begin without snapping back from the zenith.
        self.sky_progress = self.progress if ended or self._visible_status() else 0.5
        self.tick_count = max(1, int(tick_count))
        self.dots = max(0, min(4, int(dots)))
        self._update_accessible_description(time_text, phase, status, self.dots, ended)
        if digits_changed:
            # The readout is as wide as its countdown.
            self.updateGeometry()
        visual_key = (
            self.time_text,
            self.phase_text,
            self.phase_id,
            self.status_text,
            ended,
            self.tick_count,
            self.dots,
            round(self.progress * 5760),
        )
        if digits_changed or visual_key != self._visual_state_key:
            self._visual_state_key = visual_key
            self.update()

    def paintEvent(self, _event: Any) -> None:
        rect = self.rect()
        if rect.isEmpty():
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        if self._compact_readout:
            self._readout_face().paint(painter, QRectF(rect), self.palette())
        else:
            self._paint_round_dial(painter)
        if self.hasFocus():
            painter.setPen(QPen(QColor(signal_accent(self.palette())), 3))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRect(rect.adjusted(2, 2, -2, -2))

    def _dial_background_pixmap(self, geometry: _ClockGeometry) -> QPixmap | None:
        width, height = self.width(), self.height()
        if width <= 0 or height <= 0:
            return None
        dpr = float(self.devicePixelRatioF())
        key = (width, height, dpr, self.phase_id, self.dusk)
        cached = self._dial_bg_cache
        if cached is not None and cached[0] == key:
            return cached[1]
        pixmap = QPixmap(max(1, round(width * dpr)), max(1, round(height * dpr)))
        pixmap.setDevicePixelRatio(dpr)
        pixmap.fill(Qt.GlobalColor.transparent)
        bg_painter = QPainter(pixmap)
        bg_painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        _ClockRenderer(
            bg_painter,
            geometry,
            time_text=self.time_text,
            phase_text=self.phase_text,
            phase_id=self.phase_id,
            status_text=self.status_text,
            progress=self.progress,
            tick_count=self.tick_count,
            dots=self.dots,
            dusk=self.dusk,
        ).paint_static_background()
        bg_painter.end()
        self._dial_bg_cache = (key, pixmap)
        return pixmap

    def _paint_round_dial(self, painter: QPainter) -> None:
        geometry = _ClockGeometry.for_widget(self)
        background = self._dial_background_pixmap(geometry)
        handoff = None
        if self._sky_fade.state() == QVariantAnimation.State.Running:
            handoff = replace(self._previous_sky, fraction=self._sky_fade.currentValue())
        _ClockRenderer(
            painter,
            geometry,
            time_text=self.time_text,
            phase_text=self.phase_text,
            phase_id=self.phase_id,
            status_text=self._visible_status(),
            progress=self.progress,
            tick_count=self.tick_count,
            dots=self.dots,
            dusk=self.dusk,
        ).paint(background=background, handoff=handoff)

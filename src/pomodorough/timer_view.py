from __future__ import annotations

import math
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from typing import Any

from PySide6.QtCore import (
    QEvent,
    QPointF,
    QRectF,
    QSize,
    QSizeF,
    Qt,
    QVariantAnimation,
)
from PySide6.QtGui import (
    QColor,
    QFont,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
    QRadialGradient,
)
from PySide6.QtWidgets import QSizePolicy, QStyle, QWidget

from . import dial_scene as scene
from . import dial_spec as spec
from .dial_celebration import paint_earned_dot
from .localization import Strings
from .railway_palette import signal_accent
from .timer_readout_face import LEAST_SCALE, ReadoutFace, ReadoutState


@dataclass(frozen=True)
class _ClockGeometry:
    side: float
    dial: QRectF
    center: QPointF
    radius: float

    @classmethod
    def for_widget(cls, widget: QWidget) -> _ClockGeometry:
        side = min(widget.width(), widget.height())
        dial = QRectF(
            (widget.width() - side) / 2,
            (widget.height() - side) / 2,
            side,
            side,
        )
        return cls(side, dial, dial.center(), side / 2)

    def unit(self) -> float:
        """Widget pixels per unit of the spec's 100-unit square."""
        return self.side / 100

    def arc_rect(self) -> QRectF:
        ring = spec.RING_RADIUS * self.unit()
        return QRectF(self.center.x() - ring, self.center.y() - ring, 2 * ring, 2 * ring)

    def display_board(self) -> QRectF:
        return QRectF(
            self.center.x() - self.radius * 0.72,
            self.center.y() - self.radius * 0.27,
            self.radius * 1.44,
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


def _split_status_symbol(text: str) -> tuple[str, str]:
    for symbol in ("▶︎", "⏸︎", "▶", "⏸"):
        if text.endswith(" " + symbol):
            return text[: -(len(symbol) + 1)], symbol[0]
        if text == symbol:
            return "", symbol[0]
    return text, ""


def _paint_status_glyph(
    painter: QPainter, symbol: str, box: QRectF, ink: QColor
) -> None:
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
    elif symbol == "⏸":
        bar_w = max(1.5, box.width() * 0.34)
        radius = min(bar_w * 0.3, 1.5)
        painter.drawRoundedRect(
            QRectF(box.left(), box.top(), bar_w, box.height()), radius, radius
        )
        painter.drawRoundedRect(
            QRectF(box.right() - bar_w, box.top(), bar_w, box.height()),
            radius,
            radius,
        )
    painter.restore()


def _paint_label_with_glyph(
    painter: QPainter, rect: QRectF, text: str, ink: QColor
) -> None:
    base, symbol = _split_status_symbol(text)
    if not symbol:
        painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, text)
        return
    metrics = painter.fontMetrics()
    glyph_h = max(4.0, metrics.ascent() * 0.72)
    glyph_w = glyph_h * (0.85 if symbol == "▶" else 0.78)
    gap = max(2.0, glyph_h * 0.4) if base else 0.0
    text_w = metrics.horizontalAdvance(base) if base else 0.0
    total_w = text_w + gap + glyph_w
    left = rect.center().x() - total_w / 2
    if base:
        text_rect = QRectF(left, rect.top(), text_w, rect.height())
        painter.drawText(
            text_rect,
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            base,
        )
    glyph_rect = QRectF(
        left + text_w + gap,
        rect.center().y() - glyph_h / 2,
        glyph_w,
        glyph_h,
    )
    _paint_status_glyph(painter, symbol, glyph_rect, ink)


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
        task_text: str = "",
    ) -> None:
        self.painter = painter
        self.geometry = geometry
        self.time_text = time_text
        self.phase_id = phase_id
        self.theme = scene.theme_for(phase_id)
        # Ink of the night side while the sky changes; a break keeps its own.
        self.night_theme = self.theme
        self.daylight_ink = phase_id == "focus"
        self.night = float(not self.daylight_ink)
        self.twilight = 0.0
        self.phase_text = phase_text
        self.status_text = status_text
        self.progress = progress
        self.tick_count = max(1, int(tick_count))
        self.dots = max(0, min(4, int(dots)))
        self.task_text = task_text.strip()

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
        self._paint_task()

    def _paint_handoff(self, _background: QPixmap, handoff: _SkyHandoff) -> _ClockRenderer:
        outgoing = _ClockRenderer(
            self.painter, self.geometry, time_text="", phase_text="", status_text="",
            phase_id=handoff.previous_phase, progress=handoff.previous_arc,
            tick_count=handoff.previous_ticks,
        )
        if outgoing.daylight_ink:
            self.night = handoff.fraction
        else:
            self.night = 1 - handoff.fraction
            self.night_theme = outgoing.theme
        # A continuous ink blend would disappear against the sky at twilight.
        self.twilight = 1 - abs(2 * handoff.fraction - 1)
        self.daylight_ink = self.night < spec.TRANSITION_INK_SWITCH
        twilight = self.twilight
        with self._in_dial_units():
            scene.paint_sky(self.painter, outgoing.theme)
            self.painter.setOpacity(handoff.fraction)
            scene.paint_sky(self.painter, self.theme)
            self.painter.setOpacity(1.0)
            scene.paint_twilight_sky(self.painter, twilight)
        outgoing._paint_phase(
            1 - handoff.fraction, handoff.previous_progress,
            departing=not handoff.rewinding, twilight=twilight,
        )
        self._paint_phase(handoff.fraction, departing=handoff.rewinding, twilight=twilight)
        outgoing._paint_land(1.0)
        self._paint_land(handoff.fraction)
        return outgoing

    def paint_static_background(self) -> None:
        if not self._has_drawable_size():
            return
        with self._in_dial_units():
            scene.paint_sky(self.painter, self.theme)
        self._paint_land(1.0)

    @contextmanager
    def _in_dial_units(self) -> Iterator[QPainter]:
        """Paint in the spec's 100-unit square, clipped to the disc."""
        dial = self.geometry.dial
        painter = self.painter
        painter.save()
        clip = QPainterPath()
        clip.addEllipse(dial)
        painter.setClipPath(clip)
        painter.translate(dial.topLeft())
        painter.scale(dial.width() / 100, dial.height() / 100)
        try:
            yield painter
        finally:
            painter.restore()

    def _ink_theme(self) -> spec.DialTheme:
        return spec.FOCUS if self.daylight_ink else self.night_theme

    def _ink(self, color: str) -> QColor:
        # Deepen dark ink toward black and light ink toward white at twilight. The square
        # root deepens early: the crossfading land under the dots is mid-toned by a quarter.
        target = QColor("black") if self.daylight_ink else QColor("white")
        return scene.blend_rgba(QColor(color), target, math.sqrt(self.twilight))

    def _paint_dots(self) -> None:
        radius = self.geometry.radius
        center = self.geometry.center
        dot_radius = radius * 0.019
        ink = self._ink(self._ink_theme().digits)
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

    def _paint_task(self) -> None:
        if not self.task_text:
            return
        radius = self.geometry.radius
        rect = QRectF(0, 0, radius * 0.72, radius * 0.13)
        rect.moveCenter(self.geometry.center + QPointF(0, radius * 0.70))
        if rect.width() <= 0 or rect.height() <= 0:
            return
        font = QFont(self.painter.font())
        font.setWeight(QFont.Weight.DemiBold)
        font.setPixelSize(max(1, round(self.geometry.side * 0.044)))
        self.painter.setFont(font)
        elided = self.painter.fontMetrics().elidedText(
            self.task_text, Qt.TextElideMode.ElideRight, max(1, int(rect.width()))
        )
        self.painter.setPen(QColor(self.theme.tick_on_land))
        self.painter.drawText(
            rect,
            Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextSingleLine,
            elided,
        )

    def _paint_land(self, opacity: float) -> None:
        """Peaks, snow, valley, foothills and the rim, in spec order."""
        with self._in_dial_units() as painter:
            painter.setOpacity(opacity)
            scene.paint_land(painter, self.theme)
            scene.paint_rim(painter, self.theme)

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
        if self.phase_id == "dusk":
            return
        if progress is None:
            progress = self._effective_progress()
        position = progress * 2 - 1
        x, y, light = scene.sky_orbit(position, visibility, departing=departing)
        night = scene.night_depth(self.phase_id, position)
        with self._in_dial_units() as painter:
            painter.setPen(Qt.PenStyle.NoPen)
            if self.phase_id == "focus":
                scene.paint_clouds(painter, visibility * (1 - twilight) ** 1.5)
            else:
                scene.paint_stars(painter, night, QPointF(x, y), visibility)
            painter.setOpacity(light)
            painter.translate(x, y)
            halo_scale = (1 - twilight) ** 2
            glow = scene.radiance(self.phase_id, progress, night)
            scene.paint_glow(painter, self.theme, spec.LIGHT_RADIANCE_RADIUS, glow * halo_scale)
            scene.paint_glow(painter, self.theme, spec.LIGHT_HALO_RADIUS, spec.LIGHT_HALO_OPACITY * halo_scale)
            self._paint_symbol()

    def _paint_symbol(self) -> None:
        scene.paint_light(self.painter, self.phase_id, self.theme)

    def _paint_ticks(self) -> None:
        with self._in_dial_units() as painter:
            painter.setOpacity(painter.opacity() * spec.TICKS_OPACITY)
            for tick in range(self.tick_count):
                angle = tick * 2 * math.pi / self.tick_count - math.pi / 2
                major = tick % spec.TICKS_MAJOR_EVERY == 0
                length = spec.TICKS_MAJOR_LENGTH if major else spec.TICKS_MINOR_LENGTH
                inner = spec.TICKS_OUTER_RADIUS - length
                middle = (inner + spec.TICKS_OUTER_RADIUS) / 2
                direction = QPointF(math.cos(angle), math.sin(angle))
                center = QPointF(spec.ORBIT_CENTER_X, spec.ORBIT_CENTER_Y)
                mid = center + direction * middle
                ink = self.theme.tick_on_land if scene.tick_on_land(mid.x(), mid.y()) else self.theme.tick
                painter.setPen(QPen(QColor(ink), spec.TICKS_WIDTH, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                painter.drawLine(center + direction * inner, center + direction * spec.TICKS_OUTER_RADIUS)

    def _paint_progress_track(self) -> None:
        stroke = spec.RING_WIDTH * self.geometry.unit()
        self.painter.setBrush(Qt.BrushStyle.NoBrush)
        self.painter.setPen(QPen(QColor(self.theme.ring_track), stroke))
        self.painter.drawEllipse(self.geometry.arc_rect())

    def _paint_progress_arc(self) -> None:
        arc = self.geometry.arc_rect()
        unit = self.geometry.unit()
        self.painter.setBrush(Qt.BrushStyle.NoBrush)
        pen = QPen(QColor(self.theme.ring), spec.RING_WIDTH * unit, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap)
        self.painter.setPen(pen)
        self.painter.drawArc(arc, 90 * 16, -round(self.progress * 360 * 16))
        angle = math.radians(self.progress * 360 - 90)
        tip = self.geometry.center + QPointF(math.cos(angle), math.sin(angle)) * (arc.width() / 2)
        self.painter.setPen(Qt.PenStyle.NoPen)
        self.painter.setBrush(QColor(spec.BRAND_TICKET))
        tip_radius = spec.RING_TIP_RADIUS * unit
        self.painter.drawEllipse(tip, tip_radius, tip_radius)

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
        warm = QColor(spec.LIGHT_SUN_TOP)
        warm.setAlphaF(108 / 255 * light)
        fill.setColorAt(0, warm)
        fade = QColor(spec.LIGHT_SUN_BOTTOM)
        fade.setAlpha(0)
        fill.setColorAt(1, fade)
        self.painter.save()
        self.painter.translate(self.geometry.center + QPointF((self.dots - 2.5) * 0.1, 0.65) * radius)
        self.painter.scale(radius * 0.60, radius * 0.23)
        self.painter.setPen(Qt.PenStyle.NoPen)
        self.painter.setBrush(fill)
        self.painter.drawEllipse(QPointF(), 1, 1)
        self.painter.restore()

    def _time_layout(self, board: QRectF) -> tuple[QRectF, QFont]:
        if getattr(self.painter.device(), "immersive", False):
            # Grow vertically for immersive readability without crossing the outer snow peaks.
            board = board.adjusted(0, -board.height() * 0.035, 0, board.height() * 0.035)
        font = QFont(self.painter.font())
        font.setWeight(QFont.Weight.Bold)
        font.setPixelSize(max(1, round(self.geometry.side * 0.28)))
        font.setLetterSpacing(QFont.SpacingType.PercentageSpacing, 95)
        font.setFeature(QFont.Tag("tnum"), 1)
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
        self.painter.setPen(self._ink(self._ink_theme().digits))
        self.painter.drawText(target, Qt.AlignmentFlag.AlignCenter, self.time_text)

    def _paint_labels(self, board: QRectF | None = None) -> None:
        board = self._display_board() if board is None else board
        ink = self._ink(self._ink_theme().label)
        self.painter.setPen(ink)
        for rect, font, text in self._label_entries(board):
            self.painter.setFont(font)
            _paint_label_with_glyph(self.painter, rect, text, ink)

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

    def _shadow_color(self) -> QColor:
        # The spec shadow is dark; behind dark day ink a dark shadow would erase the text.
        return QColor(spec.TRANSITION_SHADOW if not self.daylight_ink else spec.BRAND_SKY)

    def _paint_backlight(self, board: QRectF) -> None:
        # Twilight only: a soft shadow behind each text element, zero by day and by night.
        curve = math.sin(self.night * math.pi) ** spec.TRANSITION_SHADOW_POWER
        alpha = spec.TRANSITION_SHADOW_OPACITY * curve
        if alpha <= 0.001:
            return
        blur = spec.TRANSITION_SHADOW_BLUR * self.geometry.unit()
        # Measure before clipping: text bounds measured under a clip path come back empty.
        boxes = self._backlight_boxes(board)
        painter = self.painter
        painter.save()
        clip = QPainterPath()
        clip.addEllipse(self.geometry.dial)
        painter.setClipPath(clip)
        painter.setPen(Qt.PenStyle.NoPen)
        for box in boxes:
            _paint_blurred_box(painter, _spread(box), blur, self._shadow_color(), alpha)
        painter.restore()


def _spread(box: QRectF) -> QRectF:
    grow_x = box.width() * (spec.TRANSITION_SHADOW_SPREAD_X - 1) / 2
    grow_y = box.height() * (spec.TRANSITION_SHADOW_SPREAD_Y - 1) / 2
    return box.adjusted(-grow_x, -grow_y, grow_x, grow_y)


_BLUR_LAYERS = 8


def _paint_blurred_box(painter: QPainter, box: QRectF, blur: float, color: QColor, alpha: float) -> None:
    """A box blurred by `blur`: stacked layers from blur outside the edge to blur inside it."""
    layer = QColor(color)
    # Layers compose so the fully covered middle reaches `alpha`.
    layer.setAlphaF(1 - (1 - alpha) ** (1 / _BLUR_LAYERS))
    painter.setBrush(layer)
    # Inner layers stop at the box's middle line so a small box still gets a full core.
    deepest = min(box.width(), box.height()) / 2
    for index in range(_BLUR_LAYERS):
        inset = min(blur * (2 * index / (_BLUR_LAYERS - 1) - 1), deepest)
        corner = max(0.0, blur - inset)
        painter.drawRoundedRect(box.adjusted(inset, inset, -inset, -inset), corner, corner)


class ClockWidget(QWidget):
    def __init__(self, strings: Strings | None = None) -> None:
        super().__init__()
        self.strings = strings or Strings()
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
        self._sky_fade.setDuration(round(spec.TRANSITION_SECONDS * 1000))
        self._sky_fade.setStartValue(0.0)
        self._sky_fade.setEndValue(1.0)
        self._sky_fade.setEasingCurve(scene.sky_easing())
        self._sky_fade.valueChanged.connect(lambda _: self.update())
        self.progress = 0.0
        self.tick_count = 25
        self.dots = 0
        self.open_ended = False
        self.task_text = ""
        self._ended = False
        self._hide_status_badge = False
        self.setAccessibleName(self.strings.text("status.timer_accessible"))
        # Med: keyboard/screen-reader reachable; Tab focuses the dial and
        # assistive tech announces name + description.
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._compact_readout = False
        self._natural_size_cache: tuple[QFont, str, bool, QSizeF] | None = None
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
        has_task = bool(self.task_text)
        cached = self._natural_size_cache
        if (
            cached is not None
            and cached[0] == font
            and cached[1] == self.time_text
            and cached[2] == has_task
        ):
            return QSizeF(cached[3])
        natural = self._readout_face().natural_size()
        self._natural_size_cache = (QFont(font), self.time_text, has_task, QSizeF(natural))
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
        if self._hide_status_badge:
            return ""
        for state, symbol in (("idle", ""), ("running", "▶︎"), ("paused", "⏸︎")):
            if self.status_text.upper() == self.strings.text(f"status.rail.{state}").upper():
                return symbol
        return self.status_text

    def _dial_labels(self) -> tuple[str, str]:
        status = self._visible_status()
        flow_badge = (
            self.strings.text("phase.flow").upper()
            if self.open_ended and self.phase_id != "dusk"
            else ""
        )
        if status in ("▶︎", "⏸︎"):
            return f"{self.phase_text} {status}", flow_badge
        return self.phase_text, status or flow_badge

    def _readout_face(self) -> ReadoutFace:
        state = ReadoutState(
            self.time_text,
            *self._dial_labels(),
            self.progress,
            self.dots,
            self.task_text,
        )
        return ReadoutFace(self.font(), state, self.layoutDirection())

    def _update_accessible_description(
        self,
        time_text: str,
        phase: str,
        status: str,
        dots: int,
        ended: bool,
        task_text: str = "",
    ) -> None:
        desc_key = (time_text, phase, status, dots, ended, task_text)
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
        full = self.strings.text(
            "status.timer_description_with_progress",
            description=description,
            progress=self.strings.text("status.pomodoro_progress_value", count=dots)
            + ". " + self.strings.plural("timer.until_break", 4 - dots % 4),
        )
        if task_text:
            full = f"{full}. {self.strings.text('task.active_context', task=task_text)}"
        self.setAccessibleDescription(full)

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

    def set_task_text(self, text: str) -> None:
        cleaned = text.strip()
        if cleaned == self.task_text:
            return
        had_task = bool(self.task_text)
        self.task_text = cleaned
        self._update_accessible_description(
            self.time_text,
            self.phase_text,
            self.status_text,
            self.dots,
            self._ended,
            self.task_text,
        )
        if self._compact_readout and had_task != bool(cleaned):
            self._natural_size_cache = None
            self.updateGeometry()
        self._visual_state_key = None
        self.update()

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
        open_ended: bool = False,
        task_text: str | None = None,
        hide_status_badge: bool = False,
    ) -> None:
        self._animate_dial(phase_id, dots)
        digits_changed = len(time_text) != len(self.time_text)
        had_task = bool(self.task_text)
        self.time_text = time_text
        self.phase_id = phase_id
        self.phase_text = phase.upper()
        self.status_text = status.upper()
        self.open_ended = bool(open_ended) and not ended
        self._hide_status_badge = bool(hide_status_badge)
        self.progress = max(0.0, min(1.0, progress))
        # A completed timer previews the next interval. Land at its starting point
        # so an automatic break can begin without snapping back from the zenith.
        self.sky_progress = self.progress if ended or self._visible_status() else 0.5
        self.tick_count = max(1, int(tick_count))
        self.dots = max(0, min(4, int(dots)))
        self._ended = ended
        if task_text is not None:
            self.task_text = task_text.strip()
        self._update_accessible_description(
            time_text, phase, status, self.dots, ended, self.task_text
        )
        self._commit_visual_state(
            digits_changed=digits_changed,
            task_presence_changed=had_task != bool(self.task_text),
            ended=ended,
        )

    def _commit_visual_state(
        self, *, digits_changed: bool, task_presence_changed: bool, ended: bool
    ) -> None:
        if digits_changed or (self._compact_readout and task_presence_changed):
            # The readout is as wide as its countdown.
            self._natural_size_cache = None
            self.updateGeometry()
        visual_key = (
            self.time_text,
            self.phase_text,
            self.phase_id,
            self.status_text,
            self._hide_status_badge,
            ended,
            self.open_ended,
            self.tick_count,
            self.dots,
            self.task_text,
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
            if self._compact_readout:
                painter.drawRect(rect.adjusted(2, 2, -2, -2))
            else:
                dial_rect = _ClockGeometry.for_widget(self).dial
                painter.drawEllipse(dial_rect.adjusted(2, 2, -2, -2))

    def _dial_background_pixmap(self, geometry: _ClockGeometry) -> QPixmap | None:
        width, height = self.width(), self.height()
        if width <= 0 or height <= 0:
            return None
        dpr = float(self.devicePixelRatioF())
        key = (width, height, dpr, self.phase_id)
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
        ).paint_static_background()
        bg_painter.end()
        self._dial_bg_cache = (key, pixmap)
        return pixmap

    def _paint_round_dial(self, painter: QPainter) -> None:
        geometry = _ClockGeometry.for_widget(self)
        phase, status = self._dial_labels()
        background = self._dial_background_pixmap(geometry)
        handoff = None
        if self._sky_fade.state() == QVariantAnimation.State.Running:
            handoff = replace(self._previous_sky, fraction=self._sky_fade.currentValue())
        _ClockRenderer(
            painter,
            geometry,
            time_text=self.time_text,
            phase_text=phase,
            phase_id=self.phase_id,
            status_text=status,
            progress=self.progress,
            tick_count=self.tick_count,
            dots=self.dots,
            task_text=self.task_text,
        ).paint(background=background, handoff=handoff)

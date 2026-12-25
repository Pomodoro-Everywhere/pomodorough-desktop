"""Dial scenery painted from the generated dial spec.

Every function here draws in the spec's 100-unit square: the caller has
already translated and scaled the painter onto the dial and clipped it to
the disc. Colours, polygons, paths and orbit values come only from
``dial_spec``; this module holds no dial literals of its own.
"""

from __future__ import annotations

import math
from collections.abc import Sequence

from PySide6.QtCore import QEasingCurve, QPointF, QRectF, Qt
from PySide6.QtGui import (
    QColor,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPolygonF,
    QRadialGradient,
)

from . import dial_spec as spec
from .dial_spec import DialTheme

_THEMES: dict[str, DialTheme] = {
    "focus": spec.FOCUS,
    "short_break": spec.SHORT_BREAK,
    "long_break": spec.LONG_BREAK,
    "dusk": spec.DUSK,
}
_SQUARE = QRectF(0, 0, 100, 100)
_DISC_CENTER = QPointF(50, 50)


def blend_rgba(first: QColor, second: QColor, share: float) -> QColor:
    """Mix two colours, alpha included; the share is clamped to 0..1."""
    clamped = max(0.0, min(1.0, share))
    return QColor.fromRgbF(
        first.redF() + (second.redF() - first.redF()) * clamped,
        first.greenF() + (second.greenF() - first.greenF()) * clamped,
        first.blueF() + (second.blueF() - first.blueF()) * clamped,
        first.alphaF() + (second.alphaF() - first.alphaF()) * clamped,
    )


def sky_easing() -> QEasingCurve:
    """The spec's cubic-bezier sky easing."""
    x1, y1, x2, y2 = spec.TRANSITION_EASING
    curve = QEasingCurve(QEasingCurve.Type.BezierSpline)
    curve.addCubicBezierSegment(QPointF(x1, y1), QPointF(x2, y2), QPointF(1, 1))
    return curve


def theme_for(phase_id: str) -> DialTheme:
    """Theme of a timer phase; an unknown phase draws as focus."""
    return _THEMES.get(phase_id, spec.FOCUS)


def spec_path(segments: Sequence[tuple[str, tuple[float, ...]]]) -> QPainterPath:
    """Build a path from the spec's (verb, coordinates) segments."""
    path = QPainterPath()
    for verb, values in segments:
        points = [QPointF(values[i], values[i + 1]) for i in range(0, len(values), 2)]
        if verb == "M":
            path.moveTo(points[0])
        elif verb == "L":
            path.lineTo(points[0])
        elif verb == "Q":
            path.quadTo(points[0], points[1])
        elif verb == "C":
            path.cubicTo(points[0], points[1], points[2])
        elif verb == "Z":
            path.closeSubpath()
        else:
            raise ValueError(f"unsupported dial path verb {verb!r}")
    return path


def _polygon(points: Sequence[tuple[float, float]]) -> QPolygonF:
    return QPolygonF([QPointF(x, y) for x, y in points])


def _vertical_gradient(stops: Sequence[tuple[float, str]], alpha: float = 1.0) -> QLinearGradient:
    gradient = QLinearGradient(0, 0, 0, 100)
    for offset, hex_color in stops:
        color = QColor(hex_color)
        color.setAlphaF(color.alphaF() * alpha)
        gradient.setColorAt(offset, color)
    return gradient


def paint_sky(painter: QPainter, theme: DialTheme) -> None:
    painter.fillRect(_SQUARE, _vertical_gradient(theme.sky))


def paint_twilight_sky(painter: QPainter, strength: float) -> None:
    """The blue-hour sky laid over both phases while the sky changes."""
    if strength <= 0.001:
        return
    painter.fillRect(_SQUARE, _vertical_gradient(spec.TRANSITION_TWILIGHT_SKY, min(1.0, strength)))


def paint_land(painter: QPainter, theme: DialTheme) -> None:
    snow = QColor(theme.snow)
    snow.setAlphaF(theme.snow_opacity)
    painter.setPen(Qt.PenStyle.NoPen)
    for color, ridge in (
        (QColor(theme.peaks), spec.LAND_PEAKS),
        (snow, spec.LAND_ICE_FIELD),
        (snow, spec.LAND_SUMMIT),
        (QColor(theme.valley), spec.LAND_VALLEY),
        (QColor(theme.foothills), spec.LAND_FOOTHILLS),
    ):
        painter.setBrush(color)
        painter.drawPolygon(_polygon(ridge))


def paint_rim(painter: QPainter, theme: DialTheme) -> None:
    """The thin rim on the edge of the disc, drawn after the land."""
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.setPen(QPen(QColor(theme.rim), spec.RING_RIM_WIDTH))
    radius = 50 - spec.RING_RIM_WIDTH / 2
    painter.drawEllipse(_DISC_CENTER, radius, radius)


def paint_clouds(painter: QPainter, visibility: float) -> None:
    painter.save()
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(spec.BRAND_PORCELAIN))
    for segments, opacity in (
        (spec.CLOUDS_WEST, spec.CLOUDS_WEST_OPACITY),
        (spec.CLOUDS_EAST, spec.CLOUDS_EAST_OPACITY),
    ):
        painter.setOpacity(opacity * visibility)
        painter.drawPath(spec_path(segments))
    painter.restore()


def paint_stars(painter: QPainter, night: float, light: QPointF, visibility: float) -> None:
    """Stars fade near the moon and come out as the night deepens."""
    painter.save()
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(spec.BRAND_PORCELAIN))
    halo = spec.LIGHT_HALO_RADIUS / 2
    for x, y, radius in spec.STARS:
        # A star fades out inside the moon's halo, so the moon never sits on one.
        distance = math.hypot(light.x() - x, light.y() - y)
        clearance = max(0.0, min(1.0, (distance - halo) / halo))
        painter.setOpacity(visibility * clearance * night)
        painter.drawEllipse(QPointF(x, y), radius, radius)
    painter.restore()


def sky_orbit(position: float, visibility: float, *, departing: bool) -> tuple[float, float, float]:
    """Centre and opacity of the light on its arc, at ``position`` in [-1, 1].

    While the sky changes, the light travels to the set edge over the first
    ``ORBIT_SET_SHARE`` of the change and fades on the outer half of that
    trip, so both arcs overlap at twilight.
    """
    x = spec.ORBIT_REACH_X * position
    height = spec.ORBIT_TOP_RISE - spec.ORBIT_SIDE_DROP * position ** 2
    radius = math.hypot(x, height)
    start = math.atan2(x, height)
    edge = math.radians(spec.ORBIT_SET_DEGREES if departing else -spec.ORBIT_SET_DEGREES)
    travel = min(1.0, (1 - visibility) / spec.ORBIT_SET_SHARE)
    angle = start + (edge - start) * travel
    fade = max(0.0, 2 * travel - 1)
    opacity = 1 - fade * fade * (3 - 2 * fade)
    return (
        spec.ORBIT_CENTER_X + radius * math.sin(angle),
        spec.ORBIT_CENTER_Y - radius * math.cos(angle),
        opacity,
    )


def night_depth(phase_id: str, position: float) -> float:
    """How dark a break sky is: deepest at the top of the arc."""
    if phase_id == "focus":
        return 0.0
    return 1 - spec.LIGHT_NIGHT_FADE * position ** 2


def radiance(phase_id: str, progress: float, night: float) -> float:
    if phase_id == "focus":
        return spec.LIGHT_FOCUS_GLOW_START + spec.LIGHT_FOCUS_GLOW_GAIN * progress
    return spec.LIGHT_BREAK_GLOW_START + spec.LIGHT_BREAK_GLOW_GAIN * night


def paint_glow(painter: QPainter, theme: DialTheme, radius: float, intensity: float) -> None:
    """A soft glow of the light's own colour, centred on the painter origin."""
    halo = QRadialGradient(QPointF(), radius)
    glow = QColor(theme.light)
    glow.setAlphaF(max(0.0, min(1.0, intensity)))
    halo.setColorAt(0, glow)
    glow.setAlpha(0)
    halo.setColorAt(1, glow)
    painter.setBrush(halo)
    painter.drawEllipse(QPointF(), radius, radius)


def paint_light(painter: QPainter, phase_id: str, theme: DialTheme) -> None:
    """The sun in focus or the crescent moon in a break, at the painter origin."""
    if phase_id != "focus":
        painter.setBrush(QColor(theme.light))
        painter.drawPath(spec_path(spec.LIGHT_MOON))
        return
    radius = spec.LIGHT_SUN_RADIUS
    sun = QLinearGradient(0, -radius, 0, radius)
    sun.setColorAt(0, QColor(spec.LIGHT_SUN_TOP))
    sun.setColorAt(1, QColor(spec.LIGHT_SUN_BOTTOM))
    painter.setBrush(sun)
    painter.drawEllipse(QPointF(), radius, radius)


def tick_on_land(x: float, y: float) -> bool:
    """A tick whose middle sits over land takes the on-land ink."""
    if y >= spec.TICKS_LAND_FROM_Y:
        return True
    return x > spec.ORBIT_CENTER_X and y >= spec.TICKS_EAST_LAND_FROM_Y

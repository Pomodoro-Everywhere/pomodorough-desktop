"""One focus firework, drawn in units of the newly earned dot's radius."""

import math

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QLinearGradient, QPainter, QPainterPath, QPen, QRadialGradient

from .dial_spec import BRAND_MINT
from .railway_palette import PORCELAIN, TICKET

# Launch above and below the row, leaving a clear lane through adjacent dots.
# Each pair is an angle from vertical and a reach in dot radii.
_RAYS = (
    (-58, 13.8), (-44, 8.4), (-29, 9.7), (-6, 7.1), (18, 9.6), (39, 7.6), (55, 13.2),
    (114, 12.1), (132, 8.5), (153, 12.9), (177, 9.6), (199, 12.6), (220, 9.3), (243, 13.5),
)
_FINALE_RAYS = (
    (-68, 20.5), (-52, 16.0), (-36, 18.8), (-18, 15.2), (0, 17.5), (20, 15.8), (38, 19.0), (54, 16.4), (69, 20.2),
    (108, 18.5), (126, 14.8), (144, 19.2), (165, 15.5), (186, 18.9), (207, 15.2), (228, 19.4), (249, 17.8),
)
_MOON_MINT = BRAND_MINT
_IGNITION = 0.24
_FINALE_IGNITION = 0.42


def _spark_position(angle: int, reach: float, age: float) -> QPointF:
    radians = math.radians(angle)
    travel = reach * age * (2 - age)
    # Compress the upper fan to leave space for the timer's status line.
    height = -math.cos(radians) * travel
    return QPointF(math.sin(radians) * travel, max(height, height * 0.64) + 3.8 * age**2)


def _twinkle(painter: QPainter, head: QPointF, radius: float) -> None:
    star = QPainterPath()
    star.moveTo(0, -radius)
    for x, y in ((1, 0), (0, 1), (-1, 0), (0, -1)):
        star.quadTo(QPointF(), QPointF(x, y) * radius)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(PORCELAIN))
    painter.drawPath(star.translated(head))


def _paint_sparks(
    painter: QPainter,
    time: float,
    rays: tuple[tuple[int, float], ...] = _RAYS,
    ignition: float = _IGNITION,
    span: float = 0.66,
) -> None:
    for index, (angle, reach) in enumerate(rays):
        delay = (index * 3 % 5) * 0.022
        age = (time - ignition - delay) / (span - (index % 3) * 0.04)
        if not 0 < age < 1:
            continue
        painter.setOpacity(min(1.0, age * 9, (1 - age) ** 2 * 4))
        start = max(0, age - 0.42)
        tail = _spark_position(angle, reach, start)
        head = _spark_position(angle, reach, age)
        mid = _spark_position(angle, reach, (age + start) / 2)
        path = QPainterPath(tail)
        path.quadTo(2 * mid - (tail + head) / 2, head)
        color = QColor(_MOON_MINT if index % 3 == 1 else TICKET)
        streak = QLinearGradient(tail, head)
        streak.setColorAt(1, color)
        color.setAlpha(0)
        streak.setColorAt(0, color)
        painter.setPen(QPen(streak, 0.48 * (1 - age * 0.7), Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawPath(path)
        if index % 3 == 0:
            _twinkle(painter, head, 1.09 * math.sin(math.pi * age))
        else:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(PORCELAIN))
            painter.drawEllipse(head, 0.30, 0.30)


def paint_earned_dot(
    painter: QPainter, center: QPointF, radius: float, ink: QColor, time: float, *, finale: bool = False,
) -> None:
    painter.save()
    painter.translate(center)
    painter.scale(radius, radius)
    _paint_sparks(painter, time)
    if finale:
        _paint_sparks(painter, time, _FINALE_RAYS, _FINALE_IGNITION, 0.56)
    painter.setOpacity(1.0)
    pulse = math.exp(-(((time - _IGNITION) / 0.105) ** 2))
    glow = QRadialGradient(QPointF(), 5.4 if finale else 4.0)
    light = QColor(TICKET)
    light.setAlphaF((0.86 if finale else 0.72) * pulse)
    glow.setColorAt(0, light)
    light.setAlpha(0)
    glow.setColorAt(1, light)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(glow)
    painter.drawEllipse(QPointF(), glow.radius(), glow.radius())
    painter.scale(1 + 0.46 * pulse, 1 + 0.46 * pulse)
    fill = min(time / _IGNITION, 1.0)
    charge = QColor(ink)
    charge.setAlphaF(fill * 0.5)
    painter.setBrush(charge)
    painter.setPen(QPen(ink, 0.36))
    painter.drawEllipse(QPointF(), 1.0, 1.0)
    painter.setClipRect(QRectF(-1, -1, 2 * fill, 2))
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(ink)
    painter.drawEllipse(QPointF(), 1.0, 1.0)
    painter.restore()
